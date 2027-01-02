from __future__ import annotations

import functools
import itertools
import operator
import re
from collections.abc import Iterable
from datetime import datetime, timedelta

import pandas as pd
import numpy as np
from timely_beliefs import NominalDuration
from timely_beliefs.utils import resolution_to_bins
from flask import current_app
from marshmallow import ValidationError

from flexmeasures import Asset, Sensor
from flexmeasures.data import db
from flexmeasures.data.models.planning import (
    FlowCommitment,
    Scheduler,
    SchedulerOutputType,
    StockCommitment,
)
from flexmeasures.data.models.planning.end_value import (
    RELATIVE_BREACH_PRICE,
    STOCK_VALUE_NAME,
    TypicalClock,
    TypicalPeriod,
    TypicalStock,
    reachable_levels,
    stock_value_commitments,
    typical_bounds,
    typical_deviations,
    value_of_unchanged_stock,
    value_stocks,
)
from flexmeasures.data.models.planning.devices import (
    DeviceInventory,
    _resolve_stock_key,
    group_key_label,
    resolve_group_reference,
)
from flexmeasures.data.models.planning.linear_optimization import device_scheduler
from flexmeasures.data.models.planning.curve_chain import ConvexPWL
from flexmeasures.data.models.planning.mode_exchanges import (
    COST_SLACK,
    STOCK_NOISE,
    STOCK_TOLERANCE,
    ModeOption,
    StockCost,
    convex_pieces,
    cost_scale,
    costs_of_later_slots,
    least_cost,
)
from flexmeasures.data.models.planning.scheduling_problem import (
    PowerBand,
    banded_stock_change_interval,
    time_limit_warning,
)
from flexmeasures.data.models.planning.utils import (
    add_tiny_price_slope,
    ensure_prices_are_not_empty,
    initialize_index,
    initialize_series,
    initialize_df,
    get_power_values,
    get_continuous_series_sensor_or_quantity,
    evaluate_curve,
)
from flexmeasures.data.models.planning.exceptions import (
    InfeasibleProblemException,
    ResponseCurveSegmentError,
)
from flexmeasures.data.schemas.scheduling.storage import (
    REACTION_DIRECTIONS,
    OperationModeSchema,
    StorageFlexModelSchema,
)
from flexmeasures.data.schemas.scheduling import (
    CommodityFlexContextSchema,
    FlexContextSchema,
    MultiSensorFlexModelSchema,
    SharedSchema,
)
from flexmeasures.data.models.planning.soc_projection import (
    efficiencies_at_fastest_stock_change,
    project_off_tick_soc_at_start,
    project_off_tick_soc_constraints,
)
from flexmeasures.data.schemas.scheduling.utils import (
    flex_model_has_off_tick_soc_constraints,
    get_soc_constraint_resolution,
    should_project_off_tick_soc_constraints,
)
from flexmeasures.data.schemas.sensors import SensorReference, VariableQuantityField
from flexmeasures.data.services.scheduling_result import SchedulingJobResult
from flexmeasures.utils.calculations import (
    apply_stock_changes_and_losses,
    integrate_time_series,
)
from flexmeasures.utils.time_utils import ceil_to_resolution
from flexmeasures.utils.time_utils import get_max_planning_horizon
from flexmeasures.utils.time_utils import determine_minimum_resampling_resolution
from flexmeasures.utils.time_utils import (
    floor_to_event_start,
    to_scheduling_resolution,
    typical_length,
)
from flexmeasures.utils.unit_utils import (
    ur,
    convert_units,
    is_currency_unit,
    units_are_convertible,
)

storage_asset_types = ["one-way_evse", "two-way_evse", "battery", "heat-storage"]


ABSOLUTE_SOC_CONSTRAINT_FIELDS = (
    "soc_min",
    "soc_max",
    "soc_minima",
    "soc_maxima",
    "soc_targets",
)


#: The fields that constrain a stock, which a device pinned at zero power without a recent state of charge goes without.
_SOC_CONSTRAINT_FIELDS = (
    "soc-min",
    "soc-max",
    "soc-minima",
    "soc-maxima",
    "soc-targets",
    "soc-gain",
    "soc-usage",
)


def _has_absolute_soc_constraints(flex_model: dict) -> bool:
    """Return whether a serialized or deserialized model constrains absolute SoC.

    SoC gain and usage describe flows. Without a bound or target, they do not make
    the stock's absolute starting level relevant to the optimization.
    """
    normalized_fields = {field.replace("-", "_") for field in flex_model}
    return any(field in normalized_fields for field in ABSOLUTE_SOC_CONSTRAINT_FIELDS)


#: Key used to store and retrieve the ``SchedulingJobResult`` in RQ job metadata
#: and in the multi-result list returned by ``StorageScheduler.compute()``.
SCHEDULING_RESULT_KEY = "scheduling_result"

SOC_LOOKUP_STEPS = 4


def soc_lookup_radius(
    resolution: timedelta, slack_steps: int = SOC_LOOKUP_STEPS
) -> timedelta:
    """Return the time allowed on either side of the schedule start for an SoC reading."""
    return slack_steps * resolution


def nearest_soc_belief(
    sensor: Sensor, start: datetime, lookup_radius: timedelta, **source_filters
) -> pd.Series | None:
    """Find the nearest deterministic SoC reading, favoring the later one on a tie."""
    beliefs = sensor.search_beliefs(
        event_starts_after=start - lookup_radius,
        event_ends_before=start + lookup_radius,
        one_deterministic_belief_per_event=True,
        **source_filters,
    )
    if beliefs.empty:
        return None
    readings = beliefs.reset_index()
    distances = (readings["event_start"] - pd.Timestamp(start)).abs()
    nearest = readings[distances == distances.min()]
    return nearest.loc[nearest["event_start"].idxmax()]


def _join_ranges(
    ranges: list[tuple[float, float]], tolerance: float
) -> list[tuple[float, float]]:
    """Sorted ranges, with those that touch or overlap (within the tolerance) joined into one."""
    joined: list[tuple[float, float]] = []
    for low, high in ranges:
        if joined and low <= joined[-1][1] + tolerance:
            joined[-1] = (joined[-1][0], max(joined[-1][1], high))
        else:
            joined.append((low, high))
    return joined


def duration_of_events_around(
    schedule: pd.Series, sensor: Sensor
) -> timedelta | pd.TimedeltaIndex:
    """How long the sensor's event lasts that each value of the schedule falls in.

    This is what turns a power into the energy recorded for the event.
    For a sensor recording the energy per calendar day, the answer differs on days with a clock change.
    """
    resolution = sensor.event_resolution
    if not isinstance(resolution, NominalDuration):
        return resolution
    event_starts = pd.DatetimeIndex(
        [floor_to_event_start(t, resolution, sensor.timezone) for t in schedule.index]
    )
    return resolution.anchor(event_starts)


def resample_schedule(schedule: pd.Series, sensor: Sensor) -> pd.Series:
    """Resample a schedule to the resolution of the sensor it is recorded on, by the calendar of that sensor."""
    if isinstance(sensor.event_resolution, NominalDuration):
        schedule = schedule.tz_convert(sensor.timezone)
    return schedule.resample(resolution_to_bins(sensor.event_resolution)).mean()


class MetaStorageScheduler(Scheduler):
    """This class defines the constraints of a schedule for a storage device from the
    flex-model, flex-context, and sensor and asset attributes"""

    __version__ = None
    __author__ = "Seita"

    default_resolution = timedelta(minutes=15)

    #: Whether any flex-model device opted in to the reaction rules by setting ``react`` to true.
    #: When True and ``return_multiple`` is True, ``compute()`` also returns one ``"reaction_rule"`` entry per flexible device that set ``react``,
    #: containing per-slot values for the reaction rule: the device's setpoint as a function of the deviation ``m_uncontrolled - reference``, as a response curve,
    #: where ``m_uncontrolled`` is the measured uncontrolled power at the connection, see :ref:`reaction_rules`.
    include_reaction: bool = False

    #: What a kWh is worth at the end of the schedule, per stock, as reported with the schedule (see ``_describe_stock_value``).
    #: Empty if no stock was given a value.
    stock_values: list[dict] | tuple = ()

    COLUMNS = [
        "equals",
        "max",
        "min",
        "efficiency",
        "derivative equals",
        "derivative max",
        "derivative min",
        "derivative down efficiency",
        "derivative up efficiency",
        "stock delta",
    ]

    def compute_schedule(self) -> pd.Series | None:
        """Schedule a battery or Charge Point based directly on the latest beliefs regarding market prices within the specified time window.
        For the resulting consumption schedule, consumption is defined as positive values.

        Deprecated method in v0.14. As an alternative, use MetaStorageScheduler.compute().
        """

        return self.compute()

    @staticmethod
    def _power_bands_with_efficiencies(
        operation_modes: list[dict],
        charging_efficiency: pd.Series | float,
        discharging_efficiency: pd.Series | float,
        index: pd.DatetimeIndex,
        **query,
    ) -> list[PowerBand]:
        """The power bands of a device with an operation mode that states an efficiency of its own.

        Every band gets both efficiencies, as one value per scheduling step:
        a mode's own, or the device's where the mode states none, or where a time series or sensor it states has no value.
        They are tuples rather than arrays, because pandas compares the ``attrs`` they are carried on.
        """

        def per_step(own, device_level: pd.Series | float) -> tuple[float, ...]:
            values = pd.Series(device_level, index=index, dtype=float)
            if own is not None:
                own_values = get_continuous_series_sensor_or_quantity(
                    variable_quantity=own, unit="dimensionless", **query
                )
                values = own_values.astype(float).fillna(values)
            return tuple(values.tolist())

        return [
            PowerBand(
                *OperationModeSchema.signed_band(mode),
                up_efficiency=per_step(
                    mode.get("charging_efficiency"), charging_efficiency
                ),
                down_efficiency=per_step(
                    mode.get("discharging_efficiency"), discharging_efficiency
                ),
            )
            for mode in operation_modes
        ]

    def _get_commodity_contexts(
        self, commodities: Iterable[str] = ()
    ) -> dict[str, dict]:
        """Return commodity-specific flex-contexts.

        Supports the new format:

            "commodities": [
                {"commodity": "electricity", ...},
                {"commodity": "gas", ...},
            ]

        and keeps backwards compatibility with old top-level fields.

        :param commodities: Commodities in use by devices, each of which gets a bare context if the flex-context lists none for it,
                            as if the flex-context listed just {"commodity": ...} (see _bare_commodity_context).
        """

        commodity_contexts = {}

        for commodity_context in self.flex_context.get("commodity_contexts", []):
            commodity = commodity_context["commodity"]
            commodity_contexts[commodity] = commodity_context

        # Backwards-compatible electricity defaults from old top-level fields.
        if "electricity" not in commodity_contexts:
            commodity_contexts["electricity"] = self.flex_context

        for commodity in commodities:
            if commodity not in commodity_contexts:
                commodity_contexts[commodity] = self._bare_commodity_context(commodity)

        return commodity_contexts

    def _bare_commodity_context(self, commodity: str) -> dict:
        """Return the context of a commodity that the flex-context lists no context for.

        Such a commodity has no grid connection or prices, which makes it an internal node whose devices balance each other,
        e.g. the steam between a device turning electricity into steam and a device consuming that steam.
        Its devices relax their constraints as a bare commodity context does by default,
        rather than following the breach prices and relax flags at the top level of the flex-context, which concern electricity.
        """
        schema = CommodityFlexContextSchema()
        context = schema.load({"commodity": commodity})
        shared_currency_unit = self.flex_context.get("shared_currency_unit")
        if shared_currency_unit and is_currency_unit(shared_currency_unit):
            SharedSchema._rebase_default_context_currency(context, shared_currency_unit)
        schema.set_default_breach_prices_where_relaxed(context)
        return context

    def _prepare(self, skip_validation: bool = False) -> tuple:  # noqa: C901
        """This function prepares the required data to compute the schedule:
            - price data
            - device constraint
            - ems constraints

        :param skip_validation: If True, skip validation of constraints specified in the data.
        :returns:               Input data for the scheduler
        """

        if not self.config_deserialized:
            self.deserialize_config()

        start = self.start
        end = self.end
        resolution = self.resolution
        belief_time = self.belief_time

        # Look up the device inventory: every flex-model entry (and the flex-context's
        # inflexible devices) classified once, as the single source of truth for
        # device roles and canonical device indices. Tests may bypass deserialization
        # (setting config_deserialized) with an already deserialized flex config,
        # in which case we classify it here.
        inventory = self.device_inventory
        if inventory is None:
            inventory = DeviceInventory.from_flex_config(
                self.flex_model, self.flex_context, sensor=self.sensor
            )
            self.device_inventory = inventory

        device_models = inventory.device_flex_models

        # A device opts in to the reaction rules with its flex-model field `react`.
        self.include_reaction = any(fm.get("react") for fm in device_models)
        self._device_models = (
            device_models  # Store filtered model for later use in _build_soc_schedule
        )
        self.stock_models = inventory.stock_entries
        # The stock groups' device indices align with the device models
        self.stock_groups = inventory.stock_groups
        # Soft SoC constraints are attached to their stock (see StockCommitment.stock),
        # so the solver couples them to the stock group rather than to a device index.
        # Off-tick SoC relaxation scoping and starting-SoC projection also track
        # stocks (not devices), so look up each device's stock key.
        device_stock_key = {
            d: stock_key
            for stock_key, group_devices in self.stock_groups.items()
            for d in group_devices
        }

        # The coupling groups (converter ports sharing a coupling name) also derive from the inventory,
        # with signed coefficients per canonical device index.
        self.coupling_groups = inventory.coupling_groups

        # Balance groups for internal commodity nodes (commodities without energy prices, i.e. without a grid connection)
        # are derived further below, once the devices of each commodity are enumerated.
        self.balance_groups: dict[str, list[int]] = {}

        # Group entries (intermediate power constraints on groups of devices, e.g. a
        # sub-EMS) come classified from the inventory, together with the resolved
        # (leaf) group membership. Accessing `group_to_devices` also detects cyclic
        # group references (raising a ValueError).
        self._group_models = inventory.group_entries
        self._group_to_devices = inventory.group_to_devices
        self._group_device_shares = inventory.group_device_shares

        if not skip_validation:
            dangling = inventory.referenced_group_keys - set(
                inventory.group_entries.keys()
            )
            if dangling:
                raise ValueError(
                    "The 'group' field references "
                    f"{sorted(group_key_label(g) for g in dangling)}, but no "
                    "flex-model entry was found for it. Add a flex-model entry for "
                    "the group, carrying the group's power-capacity, "
                    "consumption-capacity and/or production-capacity."
                )
            device_only_fields = (
                "soc_at_start",
                "soc_min",
                "soc_max",
                "soc_minima",
                "soc_maxima",
                "soc_targets",
                "soc_gain",
                "soc_usage",
                "state_of_charge",
                "storage_efficiency",
                "charging_efficiency",
                "discharging_efficiency",
                "roundtrip_efficiency",
            )
            for gkey, group_entry in inventory.group_entries.items():
                offending = [
                    field for field in device_only_fields if group_entry.get(field)
                ]
                if offending:
                    raise ValueError(
                        f"Group entry for {group_key_label(gkey)} carries "
                        f"device-only field(s) {offending}, which is not allowed: "
                        "group entries only describe constraints on the group's "
                        "aggregate power."
                    )
                if not any(
                    group_entry.get(field) is not None
                    for field in (
                        "power_capacity_in_mw",
                        "consumption_capacity",
                        "production_capacity",
                    )
                ):
                    raise ValueError(
                        f"Group entry for {group_key_label(gkey)} defines none of "
                        "'power-capacity', 'consumption-capacity' or "
                        "'production-capacity'; such an entry has no effect."
                    )
            for gkey, leaves in inventory.group_to_devices.items():
                if not leaves:
                    raise ValueError(
                        f"The 'group' field references {group_key_label(gkey)}, "
                        "but no device in the flex-model belongs to that group."
                    )
                commodities = {inventory.by_index(d).commodity for d in leaves}
                if len(commodities) > 1:
                    raise ValueError(
                        f"All member devices of group {group_key_label(gkey)} must "
                        f"share the same commodity; found {sorted(commodities)}."
                    )

        # List the asset(s) and sensor(s) being scheduled
        sensors: list[Sensor | None] = inventory.power_sensors
        assets: list[Asset | None] = inventory.assets
        if self.asset is not None:
            if not isinstance(self.flex_model, list):
                self.flex_model = [self.flex_model]
            if resolution is None:
                # in case of no sensors with a non-instantaneous resolution, schedule with a 15-minute resolution
                resolution = to_scheduling_resolution(
                    determine_minimum_resampling_resolution(
                        [s.event_resolution for s in sensors if s is not None],
                        fallback_resolution=self.default_resolution,
                    )
                )

        # Work on copies of the device flex-models (aligned with the device indices,
        # unlike the unfiltered self.flex_model), so the defaults applied here don't
        # leak back into the inventory's raw entries.
        flex_model = [flex_model_d.copy() for flex_model_d in device_models]
        for flex_model_d in flex_model:
            self._default_missing_directional_capacity_to_zero(flex_model_d)
        num_flexible_devices = len(device_models)

        soc_at_start = [None] * num_flexible_devices
        soc_targets = [None] * num_flexible_devices
        soc_min = [None] * num_flexible_devices
        soc_max = [None] * num_flexible_devices
        soc_minima = [None] * num_flexible_devices
        soc_maxima = [None] * num_flexible_devices
        soc_gain = [None] * num_flexible_devices
        soc_usage = [None] * num_flexible_devices
        prefer_charging_sooner = [None] * num_flexible_devices
        prefer_curtailing_later = [None] * num_flexible_devices

        # Assign SOC constraints from stock model to the first device in each group
        for stock_id, devices in self.stock_groups.items():

            stock_model = self.stock_models.get(stock_id)

            if stock_model is None:
                continue

            d0 = devices[0]

            soc_at_start[d0] = stock_model.get("soc_at_start")
            # In multi-device mode, the soc-at-start of a stock is not resolved during deserialization
            # (unlike single-sensor mode's ensure_soc_at_start()).
            # If the stock's owning entry carries a state-of-charge sensor (or time series) but no explicit soc-at-start,
            # resolve the starting stock from it here.
            # Without this, soc_at_start stays None and the scheduler applies no stock constraints,
            # so the device could discharge more energy than its store holds.
            if soc_at_start[d0] is None:
                try:
                    resolved_soc_at_start = self._resolve_stock_soc_at_start(
                        stock_model, sensor=sensors[d0], stock_key=stock_id
                    )
                except ValueError:
                    # A stock whose devices are pinned at zero power throughout the schedule cannot change,
                    # such as a charger without a car, so its starting stock does not matter:
                    # it gets no stock constraints, as a device without a state of charge.
                    if not all(
                        self._is_pinned_idle(
                            flex_model[d], (start, end), resolution, belief_time
                        )
                        for d in devices
                    ):
                        raise
                    current_app.logger.info(
                        f"No recent state of charge for stock {stock_id}, "
                        "but its devices are pinned at zero power throughout the schedule: "
                        "scheduling it without stock constraints."
                    )
                    continue
                if resolved_soc_at_start is not None:
                    soc_at_start[d0] = resolved_soc_at_start
            soc_targets[d0] = stock_model.get("soc_targets")
            soc_min[d0] = stock_model.get("soc_min")
            if soc_min[d0] is None and soc_at_start[d0] is not None:
                soc_min[d0] = default_soc_min(stock_model)
            soc_max[d0] = stock_model.get("soc_max")
            soc_minima[d0] = stock_model.get("soc_minima")
            soc_maxima[d0] = stock_model.get("soc_maxima")
            soc_gain[d0] = stock_model.get("soc_gain")
            soc_usage[d0] = stock_model.get("soc_usage")
            prefer_charging_sooner[d0] = stock_model.get("prefer_charging_sooner")
            prefer_curtailing_later[d0] = stock_model.get("prefer_curtailing_later")

        storage_efficiency = [
            flex_model_d.get("storage_efficiency") for flex_model_d in flex_model
        ]
        # The storage efficiency is a property of the stock, not of a connected device:
        # for shared stocks, it may be defined on the entry holding the stock's SoC
        # parameters or on a single member device, and applies to all members.
        for stock_id, stock_devices in self.stock_groups.items():
            if len(stock_devices) <= 1:
                continue
            definitions = []
            stock_model = self.stock_models.get(stock_id)
            if (
                stock_model is not None
                and stock_model.get("storage_efficiency") is not None
            ):
                definitions.append(stock_model["storage_efficiency"])
            definitions.extend(
                storage_efficiency[d]
                for d in stock_devices
                if storage_efficiency[d] is not None
            )
            if len(set(map(id, definitions))) > 1:
                raise ValueError(
                    f"Multiple flex-model entries define a storage-efficiency for the same"
                    f" stock (state-of-charge sensor {stock_id}). The storage efficiency"
                    f" is a property of the shared stock, so please define it on a single"
                    f" entry."
                )
            shared_efficiency = definitions[0] if definitions else None
            for d in stock_devices:
                storage_efficiency[d] = shared_efficiency
        consumption = [flex_model_d.get("consumption") for flex_model_d in flex_model]
        production = [flex_model_d.get("production") for flex_model_d in flex_model]
        consumption_capacity = [
            flex_model_d.get("consumption_capacity") for flex_model_d in flex_model
        ]
        production_capacity = [
            flex_model_d.get("production_capacity") for flex_model_d in flex_model
        ]
        operation_modes = [
            flex_model_d.get("operation_modes") for flex_model_d in flex_model
        ]
        charging_efficiency = [
            flex_model_d.get("charging_efficiency") for flex_model_d in flex_model
        ]
        discharging_efficiency = [
            flex_model_d.get("discharging_efficiency") for flex_model_d in flex_model
        ]

        # Fetch the device's power capacity (required to keep the optimization problem bounded)
        power_capacity_in_mw = self._get_device_power_capacity(
            flex_model,
            assets,
            query_window=(start, end),
            resolution=resolution,
            beliefs_before=belief_time,
        )

        # Convert to UTC before fetching time series.
        start = pd.Timestamp(start).tz_convert("UTC")
        end = pd.Timestamp(end).tz_convert("UTC")

        # Set up commitments to optimise for.
        commitments = self.convert_to_commitments(
            query_window=(start, end),
            resolution=resolution,
            beliefs_before=belief_time,
        )

        index = initialize_index(start, end, resolution)
        commitment_quantities = initialize_series(0, start, end, resolution)

        # EMS constraints are kept per commodity (one device group per commodity).
        #
        # The site-power / site-consumption / site-production capacities
        # are enforced as hard EMS-level constraints (derivative max/min). Because each
        # commodity has its own set of devices, ``ems_constraints`` is a list of
        # DataFrames and ``ems_constraint_groups`` lists the device indices each
        # DataFrame applies to. The device_scheduler then bounds the summed flow of each
        # commodity's devices separately (instead of summing across all commodities).
        #
        # The commodity-specific breach/peak penalties below remain modelled as
        # FlowCommitments on top of these hard constraints.
        ems_constraints: list[pd.DataFrame] = []
        ems_constraint_groups: list[list[int]] = []
        # Per entry of ems_constraint_groups, the share of each device's power that counts, or None where every device counts in full.
        ems_constraint_shares: list[dict[int, float] | None] = []
        # A label per entry of ems_constraint_groups: the commodity for a whole connection, the group's reference (``asset:<id>`` or ``sensor:<id>``) for a group.
        ems_constraint_group_labels: list[str] = []

        def device_list_series(
            devices: list[int], index: pd.DatetimeIndex
        ) -> pd.Series:
            return pd.Series([tuple(devices)] * len(index), index=index, name="device")

        # The canonical device enumeration comes from the inventory: flexible devices
        # (indices lining up with the sensors and device_constraints lists), then
        # top-level (electricity) inflexible devices, then each commodity context's
        # own inflexible devices. This is the same enumeration that
        # `_compute_commodity_aggregate_schedules` relies on.
        commodity_to_devices = inventory.commodity_to_devices

        commodity_contexts = self._get_commodity_contexts(commodity_to_devices)
        price_frames_by_commodity = {}
        # Per commodity, the consumption price and the production price, as given
        energy_prices = {}

        for commodity, devices in commodity_to_devices.items():
            # Skip commodities without any devices (e.g. no electricity devices in an
            # all-gas flex-model, or a commodity context that no device refers to):
            # they need no prices, commitments or EMS constraints, and empty device
            # groups would make the optimization problem unbounded.
            if not devices:
                continue
            commodity_devices = device_list_series(devices, index)
            commodity_context = commodity_contexts.get(commodity, {})

            # Get info from commodity_context
            consumption_price_sensor = commodity_context.get("consumption_price_sensor")
            production_price_sensor = commodity_context.get("production_price_sensor")
            consumption_price = commodity_context.get(
                "consumption_price", consumption_price_sensor
            )
            production_price = commodity_context.get(
                "production_price", production_price_sensor
            )

            if production_price is None:
                production_price = consumption_price

            # A context is an internal node only when the user gave no grid-connection signal at all --
            # neither prices nor capacity fields.
            # See CommodityFlexContextSchema.fill_grid_connection_defaults, which flags this with is_internal_node.
            # A commodity given a capacity but no price still carries smart-defaulted zero prices,
            # yet it declares a grid connection, so it must not be treated as an internal node.
            is_internal_node = consumption_price is None or (
                commodity_context.get("is_internal_node", False)
                and consumption_price_sensor is None
                and production_price_sensor is None
            )

            if is_internal_node:
                if commodity == "electricity":
                    # Electricity is assumed to be grid-connected,
                    # so a missing price is treated as a configuration error rather than as an internal node.
                    raise ValueError(
                        f"Missing consumption price for commodity '{commodity}'."
                    )
                # A non-electricity commodity without energy prices is treated as an internal node,
                # e.g. a heat or steam network without a grid connection:
                # its devices must balance each other at every time step,
                # and it needs no commitments or EMS-level capacity constraints.
                current_app.logger.debug(
                    f"Commodity '{commodity}' has no energy prices; treating it as an "
                    f"internal node whose devices (indices {devices}) balance each other."
                )
                self.balance_groups[commodity] = list(devices)
                continue

            # Energy prices for this commodity.
            energy_prices[commodity] = (consumption_price, production_price)
            up_deviation_prices = get_continuous_series_sensor_or_quantity(
                variable_quantity=consumption_price,
                unit=self.flex_context["shared_currency_unit"] + "/MWh",
                query_window=(start, end),
                resolution=resolution,
                beliefs_before=belief_time,
                fill_sides=True,
            ).to_frame(name="event_value")
            ensure_prices_are_not_empty(up_deviation_prices, consumption_price)

            down_deviation_prices = get_continuous_series_sensor_or_quantity(
                variable_quantity=production_price,
                unit=self.flex_context["shared_currency_unit"] + "/MWh",
                query_window=(start, end),
                resolution=resolution,
                beliefs_before=belief_time,
                fill_sides=True,
            ).to_frame(name="event_value")
            ensure_prices_are_not_empty(down_deviation_prices, production_price)

            price_frames_by_commodity[commodity] = up_deviation_prices

            # Convert energy prices to price per MW deviation for one resolution step.
            up_price = (
                up_deviation_prices.loc[start : end - resolution]["event_value"]
                * resolution
                / pd.Timedelta("1h")
            )
            down_price = (
                down_deviation_prices.loc[start : end - resolution]["event_value"]
                * resolution
                / pd.Timedelta("1h")
            )

            commitments.append(
                FlowCommitment(
                    name=f"{commodity} net energy",
                    quantity=commitment_quantities,
                    upwards_deviation_price=up_price,
                    downwards_deviation_price=down_price,
                    commodity=commodity,
                    index=index,
                    device=commodity_devices,
                    device_group=commodity,
                )
            )

            # Commodity-specific site capacities.
            # These are not written into ems_constraints. Instead, they are added as
            # FlowCommitments that only aggregate the devices of this commodity.
            ems_power_capacity = get_continuous_series_sensor_or_quantity(
                variable_quantity=commodity_context.get("ems_power_capacity_in_mw"),
                unit="MW",
                query_window=(start, end),
                resolution=resolution,
                beliefs_before=belief_time,
                resolve_overlaps="min",
            )

            ems_consumption_capacity = get_continuous_series_sensor_or_quantity(
                variable_quantity=commodity_context.get(
                    "ems_consumption_capacity_in_mw"
                ),
                unit="MW",
                query_window=(start, end),
                resolution=resolution,
                beliefs_before=belief_time,
                max_value=ems_power_capacity,
                resolve_overlaps="min",
            )

            ems_production_capacity = -1 * get_continuous_series_sensor_or_quantity(
                variable_quantity=commodity_context.get(
                    "ems_production_capacity_in_mw"
                ),
                unit="MW",
                query_window=(start, end),
                resolution=resolution,
                beliefs_before=belief_time,
                max_value=ems_power_capacity,
                resolve_overlaps="min",
            )

            # Commodity-specific peak consumption commitment.
            if commodity_context.get("ems_peak_consumption_price") is not None:
                ems_peak_consumption = get_continuous_series_sensor_or_quantity(
                    variable_quantity=commodity_context.get(
                        "ems_peak_consumption_in_mw"
                    ),
                    unit="MW",
                    query_window=(start, end),
                    resolution=resolution,
                    beliefs_before=belief_time,
                    max_value=np.inf,  # np.nan -> np.inf to ignore commitment if no quantity is given
                    fill_sides=True,
                )
                ems_peak_consumption_price = get_continuous_series_sensor_or_quantity(
                    variable_quantity=commodity_context.get(
                        "ems_peak_consumption_price"
                    ),
                    unit=self.flex_context["shared_currency_unit"] + "/MW",
                    query_window=(start, end),
                    resolution=resolution,
                    beliefs_before=belief_time,
                    fill_sides=True,
                )

                commitments.append(
                    FlowCommitment(
                        name=f"{commodity} consumption peak",
                        quantity=ems_peak_consumption,
                        upwards_deviation_price=ems_peak_consumption_price,
                        _type="any",
                        index=index,
                        device=commodity_devices,
                        device_group=commodity,
                        commodity=commodity,
                    )
                )

            # Commodity-specific peak production commitment.
            if commodity_context.get("ems_peak_production_price") is not None:
                ems_peak_production = get_continuous_series_sensor_or_quantity(
                    variable_quantity=commodity_context.get(
                        "ems_peak_production_in_mw"
                    ),
                    unit="MW",
                    query_window=(start, end),
                    resolution=resolution,
                    beliefs_before=belief_time,
                    max_value=np.inf,  # np.nan -> np.inf to ignore commitment if no quantity is given
                    fill_sides=True,
                )
                ems_peak_production_price = get_continuous_series_sensor_or_quantity(
                    variable_quantity=commodity_context.get(
                        "ems_peak_production_price"
                    ),
                    unit=self.flex_context["shared_currency_unit"] + "/MW",
                    query_window=(start, end),
                    resolution=resolution,
                    beliefs_before=belief_time,
                    fill_sides=True,
                )

                commitments.append(
                    FlowCommitment(
                        name=f"{commodity} production peak",
                        quantity=-ems_peak_production,  # production is negative quantity
                        # negative price because peaking in the downwards (production) direction is penalized
                        downwards_deviation_price=-ems_peak_production_price,
                        _type="any",
                        index=index,
                        device=commodity_devices,
                        device_group=commodity,
                        commodity=commodity,
                    )
                )

            # Set up capacity breach commitments and EMS capacity constraints
            ems_consumption_breach_price = commodity_context.get(
                "ems_consumption_breach_price"
            )
            ems_production_breach_price = commodity_context.get(
                "ems_production_breach_price"
            )

            # Commodity-specific site consumption breach.
            if ems_consumption_breach_price is not None:

                # Convert to Series
                any_ems_consumption_breach_price = (
                    get_continuous_series_sensor_or_quantity(
                        variable_quantity=ems_consumption_breach_price,
                        unit=self.flex_context["shared_currency_unit"] + "/MW",
                        query_window=(start, end),
                        resolution=resolution,
                        beliefs_before=belief_time,
                        fill_sides=True,
                    )
                )
                all_ems_consumption_breach_price = (
                    get_continuous_series_sensor_or_quantity(
                        variable_quantity=ems_consumption_breach_price,
                        unit=self.flex_context["shared_currency_unit"]
                        + "/MW*h",  # from EUR/MWh to EUR/MW/resolution
                        query_window=(start, end),
                        resolution=resolution,
                        beliefs_before=belief_time,
                        fill_sides=True,
                    )
                )

                commitments.append(
                    FlowCommitment(
                        name=f"{commodity} any consumption breach",
                        quantity=ems_consumption_capacity,
                        # positive price because breaching in the upwards (consumption) direction is penalized
                        upwards_deviation_price=any_ems_consumption_breach_price,
                        _type="any",
                        index=index,
                        device=commodity_devices,
                        device_group=commodity,
                        commodity=commodity,
                    )
                )

                commitments.append(
                    FlowCommitment(
                        name=f"{commodity} all consumption breaches",
                        quantity=ems_consumption_capacity,
                        # positive price because breaching in the upwards (consumption) direction is penalized
                        upwards_deviation_price=all_ems_consumption_breach_price,
                        index=index,
                        device=commodity_devices,
                        device_group=commodity,
                        commodity=commodity,
                    )
                )

            # Commodity-specific site production breach.
            if ems_production_breach_price is not None:

                # Convert to Series
                any_ems_production_breach_price = (
                    get_continuous_series_sensor_or_quantity(
                        variable_quantity=ems_production_breach_price,
                        unit=self.flex_context["shared_currency_unit"] + "/MW",
                        query_window=(start, end),
                        resolution=resolution,
                        beliefs_before=belief_time,
                        fill_sides=True,
                    )
                )
                all_ems_production_breach_price = (
                    get_continuous_series_sensor_or_quantity(
                        variable_quantity=ems_production_breach_price,
                        unit=self.flex_context["shared_currency_unit"]
                        + "/MW*h",  # from EUR/MWh to EUR/MW/resolution
                        query_window=(start, end),
                        resolution=resolution,
                        beliefs_before=belief_time,
                        fill_sides=True,
                    )
                )

                # Set up commitments DataFrame to penalize any breach
                commitments.append(
                    FlowCommitment(
                        name=f"{commodity} any production breach",
                        quantity=ems_production_capacity,
                        # negative price because breaching in the downwards (production) direction is penalized
                        downwards_deviation_price=-any_ems_production_breach_price,
                        _type="any",
                        index=index,
                        device=commodity_devices,
                        device_group=commodity,
                        commodity=commodity,
                    )
                )
                # Set up commitments DataFrame to penalize each breach
                commitments.append(
                    FlowCommitment(
                        name=f"{commodity} all production breaches",
                        quantity=ems_production_capacity,
                        # negative price because breaching in the downwards (production) direction is penalized
                        downwards_deviation_price=-all_ems_production_breach_price,
                        index=index,
                        device=commodity_devices,
                        device_group=commodity,
                        commodity=commodity,
                    )
                )

            # Hard EMS-level capacity constraint for this commodity's device group.
            # If a breach price is set, the physical power capacity is the
            # hard limit (the contracted capacity is then only softly penalised via the
            # breach commitments above); otherwise the contracted capacity itself is the
            # hard limit.
            commodity_ems_constraints = initialize_df(
                StorageScheduler.COLUMNS, start, end, resolution
            )
            if ems_consumption_breach_price is not None:
                commodity_ems_constraints["derivative max"] = ems_power_capacity
            else:
                commodity_ems_constraints["derivative max"] = ems_consumption_capacity
            if ems_production_breach_price is not None:
                commodity_ems_constraints["derivative min"] = -ems_power_capacity
            else:
                commodity_ems_constraints["derivative min"] = ems_production_capacity
            ems_constraints.append(commodity_ems_constraints)
            ems_constraint_groups.append(list(devices))
            ems_constraint_shares.append(None)
            ems_constraint_group_labels.append(commodity)

        # Intermediate power constraints on groups of devices (sub-EMS's), declared via
        # the `group` field on flex-model entries. See MetaStorageScheduler._prepare
        # docstring notes on groups above.
        default_group_breach_price = ur.Quantity(
            f"10000 {self.flex_context['shared_currency_unit']}/kW"
        )
        for group_key, leaf_members in self._group_to_devices.items():
            if not leaf_members:
                continue
            group_entry = self._group_models[group_key]
            group_label = f"{group_key[0]}:{group_key[1]}"
            group_commodity = inventory.by_index(leaf_members[0]).commodity
            group_devices = device_list_series(leaf_members, index)
            group_shares = self._partial_shares(self._group_device_shares[group_key])

            group_power_capacity = get_continuous_series_sensor_or_quantity(
                variable_quantity=group_entry.get("power_capacity_in_mw"),
                unit="MW",
                query_window=(start, end),
                resolution=resolution,
                beliefs_before=belief_time,
                resolve_overlaps="min",
            )
            group_consumption_capacity = get_continuous_series_sensor_or_quantity(
                variable_quantity=group_entry.get("consumption_capacity"),
                unit="MW",
                query_window=(start, end),
                resolution=resolution,
                beliefs_before=belief_time,
                max_value=group_power_capacity,
                resolve_overlaps="min",
            )
            group_production_capacity = -1 * get_continuous_series_sensor_or_quantity(
                variable_quantity=group_entry.get("production_capacity"),
                unit="MW",
                query_window=(start, end),
                resolution=resolution,
                beliefs_before=belief_time,
                max_value=group_power_capacity,
                resolve_overlaps="min",
            )

            # Hard bound: the group's summed power (each member counting for its share) may never exceed its (physical)
            # power capacity, in either direction.
            group_ems_constraints = initialize_df(
                StorageScheduler.COLUMNS, start, end, resolution
            )
            group_ems_constraints["derivative max"] = group_power_capacity
            group_ems_constraints["derivative min"] = -group_power_capacity
            ems_constraints.append(group_ems_constraints)
            ems_constraint_groups.append(list(leaf_members))
            ems_constraint_shares.append(group_shares)
            ems_constraint_group_labels.append(group_label)

            currency_unit = self.flex_context["shared_currency_unit"]

            # Soft bound: directional (consumption/production) capacities on the group
            # are enforced via breach commitments with default breach prices (no
            # user-set prices are supported for groups), mirroring the site-level
            # ems_consumption_breach_price / ems_production_breach_price pattern.
            if group_entry.get("consumption_capacity") is not None:
                any_group_consumption_breach_price = (
                    get_continuous_series_sensor_or_quantity(
                        variable_quantity=default_group_breach_price,
                        unit=currency_unit + "/MW",
                        query_window=(start, end),
                        resolution=resolution,
                        beliefs_before=belief_time,
                        fill_sides=True,
                    )
                )
                all_group_consumption_breach_price = (
                    get_continuous_series_sensor_or_quantity(
                        variable_quantity=default_group_breach_price,
                        unit=currency_unit + "/MW*h",
                        query_window=(start, end),
                        resolution=resolution,
                        beliefs_before=belief_time,
                        fill_sides=True,
                    )
                )
                commitments.append(
                    FlowCommitment(
                        name=f"group {group_label} any consumption breach",
                        quantity=group_consumption_capacity,
                        upwards_deviation_price=any_group_consumption_breach_price,
                        _type="any",
                        index=index,
                        device=group_devices,
                        device_group=f"group:{group_label}",
                        device_share=group_shares,
                        commodity=group_commodity,
                    )
                )
                commitments.append(
                    FlowCommitment(
                        name=f"group {group_label} all consumption breaches",
                        quantity=group_consumption_capacity,
                        upwards_deviation_price=all_group_consumption_breach_price,
                        index=index,
                        device=group_devices,
                        device_group=f"group:{group_label}",
                        device_share=group_shares,
                        commodity=group_commodity,
                    )
                )

            if group_entry.get("production_capacity") is not None:
                any_group_production_breach_price = (
                    get_continuous_series_sensor_or_quantity(
                        variable_quantity=default_group_breach_price,
                        unit=currency_unit + "/MW",
                        query_window=(start, end),
                        resolution=resolution,
                        beliefs_before=belief_time,
                        fill_sides=True,
                    )
                )
                all_group_production_breach_price = (
                    get_continuous_series_sensor_or_quantity(
                        variable_quantity=default_group_breach_price,
                        unit=currency_unit + "/MW*h",
                        query_window=(start, end),
                        resolution=resolution,
                        beliefs_before=belief_time,
                        fill_sides=True,
                    )
                )
                commitments.append(
                    FlowCommitment(
                        name=f"group {group_label} any production breach",
                        quantity=group_production_capacity,
                        downwards_deviation_price=-any_group_production_breach_price,
                        _type="any",
                        index=index,
                        device=group_devices,
                        device_group=f"group:{group_label}",
                        device_share=group_shares,
                        commodity=group_commodity,
                    )
                )
                commitments.append(
                    FlowCommitment(
                        name=f"group {group_label} all production breaches",
                        quantity=group_production_capacity,
                        downwards_deviation_price=-all_group_production_breach_price,
                        index=index,
                        device=group_devices,
                        device_group=f"group:{group_label}",
                        device_share=group_shares,
                        commodity=group_commodity,
                    )
                )

        # Keep one price frame for later preference logic.
        # The existing "prefer charging sooner" code uses `up_deviation_prices`.
        # Prefer electricity prices if available, otherwise use the first commodity price.
        if "electricity" in price_frames_by_commodity:
            up_deviation_prices = price_frames_by_commodity["electricity"]
        elif price_frames_by_commodity:
            up_deviation_prices = next(iter(price_frames_by_commodity.values()))
        else:
            if not inventory.devices and not inventory.inflexible_devices:
                raise ValueError(
                    "The flex-model describes no device to schedule: none of its entries names a sensor to record its power on"
                    " (`sensor`, `consumption` or `production`)."
                )
            raise ValueError("No commodity prices were available.")
        # Commitments per device

        # StockCommitment per device to prefer a full storage by penalizing not being full
        # This corresponds to a preference for charging now rather than later, and discharging later rather than now.
        for d, (prefer_charging_sooner_d, prefer_curtailing_later_d) in enumerate(
            zip(prefer_charging_sooner, prefer_curtailing_later)
        ):
            # Mixed-device schedules can include non-storage devices such as PV.
            # These do not have a state of charge, so there is nothing to "prefer full".
            if (
                prefer_charging_sooner_d
                and soc_max[d] is not None
                and soc_at_start[d] is not None
            ):
                tiny_price_slope = (
                    add_tiny_price_slope(
                        up_deviation_prices, "event_value", order="desc"
                    )
                    - up_deviation_prices
                )
                if prefer_curtailing_later_d:
                    # Use a tiny price slope to prefer a fuller SoC sooner rather than later, by lowering penalties later
                    penalty = tiny_price_slope
                else:
                    # Constant penalty
                    penalty = tiny_price_slope.iloc[0, 0]
                commitment = StockCommitment(
                    name=f"prefer a full storage {d} sooner",
                    quantity=(soc_max[d] - soc_at_start[d])
                    * (timedelta(hours=1) / resolution),
                    upwards_deviation_price=0,
                    downwards_deviation_price=-penalty,
                    index=index,
                    device=d,
                    stock=device_stock_key.get(d),
                )
                commitments.append(commitment)

        # Set up device constraints: scheduled flexible devices for this EMS (from index 0 to D-1),
        # plus the forecasted top-level (electricity) inflexible devices, plus each commodity
        # context's own inflexible devices, in that order (the inventory's canonical order).
        device_constraints = [
            initialize_df(StorageScheduler.COLUMNS, start, end, resolution)
            for i in range(inventory.num_scheduled)
        ]
        for i, inflexible_device in enumerate(inventory.inflexible_devices):
            device_constraints[i + num_flexible_devices]["derivative equals"] = (
                get_power_values(
                    query_window=(start, end),
                    resolution=resolution,
                    beliefs_before=belief_time,
                    sensor=inflexible_device.sensor_reference
                    or inflexible_device.power_sensor,
                    consumption_is_positive=inflexible_device.consumption_is_positive,
                )
            )

        # Create the device constraints for all the flexible devices
        for d in range(num_flexible_devices):
            sensor_d = sensors[d]
            asset_d = assets[d]
            # The context of the device's commodity, which holds the breach prices for its constraints
            device_context = commodity_contexts.get(
                inventory.by_index(d).commodity, self.flex_context
            )

            # fetch SOC constraints from sensors
            if isinstance(soc_targets[d], (Sensor, SensorReference)):
                soc_targets[d] = get_continuous_series_sensor_or_quantity(
                    variable_quantity=soc_targets[d],
                    unit="MWh",
                    query_window=(start + resolution, end + resolution),
                    resolution=resolution,
                    beliefs_before=belief_time,
                    as_instantaneous_events=True,
                    resolve_overlaps="first",
                )
                # todo: check flex-model for soc_minima_breach_price and soc_maxima_breach_price fields; if these are defined, create a StockCommitment using both prices (if only 1 price is given, still create the commitment, but only penalize one direction)
            if isinstance(soc_minima[d], (Sensor, SensorReference)):
                soc_minima[d] = get_continuous_series_sensor_or_quantity(
                    variable_quantity=soc_minima[d],
                    unit="MWh",
                    query_window=(start + resolution, end + resolution),
                    resolution=resolution,
                    beliefs_before=belief_time,
                    as_instantaneous_events=True,
                    resolve_overlaps="max",
                )
            if isinstance(soc_maxima[d], (Sensor, SensorReference)):
                soc_maxima[d] = get_continuous_series_sensor_or_quantity(
                    variable_quantity=soc_maxima[d],
                    unit="MWh",
                    query_window=(start + resolution, end + resolution),
                    resolution=resolution,
                    beliefs_before=belief_time,
                    as_instantaneous_events=True,
                    resolve_overlaps="min",
                )

            power_capacity_in_mw[d] = get_continuous_series_sensor_or_quantity(
                variable_quantity=power_capacity_in_mw[d],
                unit="MW",
                query_window=(start, end),
                resolution=resolution,
                beliefs_before=belief_time,
                min_value=0,  # capacities are positive by definition
                resolve_overlaps="min",
            )
            device_constraints[d]["derivative max"] = power_capacity_in_mw[d]
            device_constraints[d]["derivative min"] = -power_capacity_in_mw[d]

            # Power bands (S2 operation modes): carried on the constraints frame,
            # in signed MW (positive is consumption), for the device scheduler.
            if operation_modes[d]:
                device_constraints[d].attrs["operation_modes"] = [
                    PowerBand(*OperationModeSchema.signed_band(mode))
                    for mode in operation_modes[d]
                ]

            if sensor_d is not None and sensor_d.get_attribute(
                "is_strictly_non_positive"
            ):
                production_capacity_d = pd.Series(
                    0, index=power_capacity_in_mw[d].index
                )
                device_constraints[d]["derivative min"] = 0
            else:
                production_capacity_d = get_continuous_series_sensor_or_quantity(
                    variable_quantity=production_capacity[d],
                    unit="MW",
                    query_window=(start, end),
                    resolution=resolution,
                    beliefs_before=belief_time,
                    max_value=power_capacity_in_mw[d],
                    min_value=0,  # capacities are positive by definition
                    resolve_overlaps="min",
                )
                # Explicit zero production capacity is a physical impossibility (e.g.
                # a heat pump), not an economic limit — keep it hard even when
                # relax-constraints injects production-breach-price. Non-zero
                # production capacities may still be softened. See issue #2323.
                if (
                    device_context.get("production_breach_price") is not None
                    and production_capacity[d] is not None
                    and production_capacity_d.max() > 0
                ):
                    # production-capacity will become a soft constraint
                    production_breach_price = device_context["production_breach_price"]
                    any_production_breach_price = (
                        get_continuous_series_sensor_or_quantity(
                            variable_quantity=production_breach_price,
                            unit=self.flex_context["shared_currency_unit"] + "/MW",
                            query_window=(start, end),
                            resolution=resolution,
                            beliefs_before=belief_time,
                            fill_sides=True,
                        )
                    )
                    all_production_breach_price = (
                        get_continuous_series_sensor_or_quantity(
                            variable_quantity=production_breach_price,
                            unit=self.flex_context["shared_currency_unit"]
                            + "/MW*h",  # from EUR/MWh to EUR/MW/resolution
                            query_window=(start, end),
                            resolution=resolution,
                            beliefs_before=belief_time,
                            fill_sides=True,
                        )
                    )
                    # Set up commitments DataFrame
                    commitment = FlowCommitment(
                        name=f"any production breach device {d}",
                        quantity=-production_capacity_d,
                        # negative price because breaching in the downwards (production) direction is penalized
                        downwards_deviation_price=-any_production_breach_price,
                        index=index,
                        _type="any",
                        device=d,
                    )
                    commitments.append(commitment)

                    commitment = FlowCommitment(
                        name=f"all production breaches device {d}",
                        quantity=-production_capacity_d,
                        # negative price because breaching in the downwards (production) direction is penalized
                        downwards_deviation_price=-all_production_breach_price,
                        index=index,
                        device=d,
                    )
                    commitments.append(commitment)
                else:
                    # production-capacity will become a hard constraint
                    device_constraints[d]["derivative min"] = -production_capacity_d
            if sensor_d is not None and sensor_d.get_attribute(
                "is_strictly_non_negative"
            ):
                consumption_capacity_d = pd.Series(
                    0, index=power_capacity_in_mw[d].index
                )
                device_constraints[d]["derivative max"] = 0
            else:
                consumption_capacity_d = get_continuous_series_sensor_or_quantity(
                    variable_quantity=consumption_capacity[d],
                    unit="MW",
                    query_window=(start, end),
                    resolution=resolution,
                    beliefs_before=belief_time,
                    min_value=0,  # capacities are positive by definition
                    max_value=power_capacity_in_mw[d],
                    resolve_overlaps="min",
                )
                # Explicit zero consumption capacity is a physical impossibility
                # (e.g. a pure generator), not an economic limit — keep it hard
                # even when relax-constraints injects consumption-breach-price.
                # Non-zero consumption capacities may still be softened. See #2323.
                if (
                    device_context.get("consumption_breach_price") is not None
                    and consumption_capacity[d] is not None
                    and consumption_capacity_d.max() > 0
                ):
                    # consumption-capacity will become a soft constraint
                    consumption_breach_price = device_context[
                        "consumption_breach_price"
                    ]
                    any_consumption_breach_price = (
                        get_continuous_series_sensor_or_quantity(
                            variable_quantity=consumption_breach_price,
                            unit=self.flex_context["shared_currency_unit"] + "/MW",
                            query_window=(start, end),
                            resolution=resolution,
                            beliefs_before=belief_time,
                            fill_sides=True,
                        )
                    )
                    all_consumption_breach_price = (
                        get_continuous_series_sensor_or_quantity(
                            variable_quantity=consumption_breach_price,
                            unit=self.flex_context["shared_currency_unit"]
                            + "/MW*h",  # from EUR/MWh to EUR/MW/resolution
                            query_window=(start, end),
                            resolution=resolution,
                            beliefs_before=belief_time,
                            fill_sides=True,
                        )
                    )
                    # Set up commitments DataFrame
                    commitment = FlowCommitment(
                        name=f"any consumption breach device {d}",
                        quantity=consumption_capacity_d,
                        upwards_deviation_price=any_consumption_breach_price,
                        index=index,
                        _type="any",
                        device=d,
                    )
                    commitments.append(commitment)

                    commitment = FlowCommitment(
                        name=f"all consumption breaches device {d}",
                        quantity=consumption_capacity_d,
                        upwards_deviation_price=all_consumption_breach_price,
                        index=index,
                        device=d,
                    )
                    commitments.append(commitment)
                else:
                    # consumption-capacity will become a hard constraint
                    device_constraints[d]["derivative max"] = consumption_capacity_d

            # Apply round-trip efficiency evenly to charging and discharging
            charging_efficiency[d] = (
                get_continuous_series_sensor_or_quantity(
                    variable_quantity=charging_efficiency[d],
                    unit="dimensionless",
                    query_window=(start, end),
                    resolution=resolution,
                    beliefs_before=belief_time,
                )
                .astype(float)
                .fillna(1)
            )
            discharging_efficiency[d] = (
                get_continuous_series_sensor_or_quantity(
                    variable_quantity=discharging_efficiency[d],
                    unit="dimensionless",
                    query_window=(start, end),
                    resolution=resolution,
                    beliefs_before=belief_time,
                )
                .astype(float)
                .fillna(1)
            )

            roundtrip_efficiency = flex_model[d].get(
                "roundtrip_efficiency",
                asset_d.flex_model.get("roundtrip-efficiency", 1),
            )

            # if roundtrip efficiency is provided in the flex-model or defined as an asset attribute
            if (
                "roundtrip_efficiency" in flex_model[d]
                or asset_d.flex_model.get("roundtrip-efficiency") is not None
            ):
                charging_efficiency[d] = roundtrip_efficiency**0.5
                discharging_efficiency[d] = roundtrip_efficiency**0.5

            # An operation mode may convert at an efficiency of its own, instead of the device's.
            # The efficiencies at which the device could move its stock the fastest say what it can reach between scheduling ticks.
            fastest_charging_efficiency = charging_efficiency[d]
            fastest_discharging_efficiency = discharging_efficiency[d]
            if any(
                "charging_efficiency" in mode or "discharging_efficiency" in mode
                for mode in operation_modes[d] or []
            ):
                bands = self._power_bands_with_efficiencies(
                    operation_modes[d],
                    charging_efficiency[d],
                    discharging_efficiency[d],
                    index=device_constraints[d].index,
                    query_window=(start, end),
                    resolution=resolution,
                    beliefs_before=belief_time,
                )
                device_constraints[d].attrs["operation_modes"] = bands
                fastest_charging_efficiency, fastest_discharging_efficiency = (
                    efficiencies_at_fastest_stock_change(
                        bands, consumption_capacity_d, production_capacity_d
                    )
                )

            # Project off-tick point-like SoC constraints onto the scheduling ticks
            # before they are turned into soft commitments or hard constraints,
            # so that both paths consume on-tick events.
            if should_project_off_tick_soc_constraints(sensor_d):
                # A starting SoC known at an off-tick time within the first
                # scheduling interval bounds the SoC on the next tick. The timing
                # is tracked per stock; a None key covers the single-sensor case
                # where the stock key cannot be resolved at record time.
                soc_at_start_datetimes = getattr(self, "soc_at_start_datetimes", {})
                soc_at_start_time = soc_at_start_datetimes.get(device_stock_key.get(d))
                if soc_at_start_time is None:
                    soc_at_start_time = soc_at_start_datetimes.get(None)
                if soc_at_start_time is not None and soc_at_start[d] is not None:
                    soc_maxima[d], soc_minima[d] = project_off_tick_soc_at_start(
                        soc_at_start_time,
                        soc_at_start[d],
                        soc_maxima[d],
                        soc_minima[d],
                        start,
                        consumption_capacity_d,
                        production_capacity_d,
                        resolution,
                        soc_min[d],
                        soc_max[d],
                        charging_efficiency=fastest_charging_efficiency,
                        discharging_efficiency=fastest_discharging_efficiency,
                    )
                (
                    soc_targets[d],
                    soc_maxima[d],
                    soc_minima[d],
                ) = project_off_tick_soc_constraints(
                    soc_targets[d],
                    soc_maxima[d],
                    soc_minima[d],
                    consumption_capacity_d,
                    production_capacity_d,
                    resolution,
                    soc_min[d],
                    soc_max[d],
                    charging_efficiency=fastest_charging_efficiency,
                    discharging_efficiency=fastest_discharging_efficiency,
                )

            # The limits as given, before relaxation turns any of them into priced commitments:
            # a reaction must not breach a limit the plan may breach at a price, so the band narrowing sees these.
            unrelaxed_soc_limits = (soc_targets[d], soc_maxima[d], soc_minima[d])

            # The SoC breach prices of this device (those of its priority, if it names one, or else those of its commodity).
            soc_minima_breach_price = self._soc_breach_price(
                commodity_contexts,
                inventory.by_index(d).commodity,
                flex_model[d],
                "soc_minima_breach_price",
            )
            soc_maxima_breach_price = self._soc_breach_price(
                commodity_contexts,
                inventory.by_index(d).commodity,
                flex_model[d],
                "soc_maxima_breach_price",
            )

            if (
                soc_minima_breach_price is not None
                and soc_minima[d] is not None
                and self._soc_relaxation_applies_to(device_stock_key.get(d), sensor_d)
            ):
                any_soc_minima_breach_price = get_continuous_series_sensor_or_quantity(
                    variable_quantity=soc_minima_breach_price,
                    unit=self.flex_context["shared_currency_unit"] + "/MWh",
                    query_window=(start + resolution, end + resolution),
                    resolution=resolution,
                    beliefs_before=belief_time,
                    fill_sides=True,
                ).shift(-1, freq=resolution)
                all_soc_minima_breach_price = get_continuous_series_sensor_or_quantity(
                    variable_quantity=soc_minima_breach_price,
                    unit=self.flex_context["shared_currency_unit"]
                    + "/MWh*h",  # from EUR/MWh² to EUR/MWh/resolution
                    query_window=(start + resolution, end + resolution),
                    resolution=resolution,
                    beliefs_before=belief_time,
                    fill_sides=True,
                ).shift(-1, freq=resolution)
                # Set up commitments DataFrame
                # soc_minima_d is a temp variable because add_storage_constraints can't deal with Series yet
                soc_minima_d = get_continuous_series_sensor_or_quantity(
                    variable_quantity=soc_minima[d],
                    unit="MWh",
                    query_window=(start + resolution, end + resolution),
                    resolution=resolution,
                    beliefs_before=belief_time,
                    as_instantaneous_events=True,
                    resolve_overlaps="max",
                )
                # shift soc minima by one resolution (they define a state at a certain time,
                # while the commitment defines what the total stock should be at the end of a time slot,
                # where the time slot is indexed by its starting time)
                soc_minima_d = soc_minima_d.shift(-1, freq=resolution) * (
                    timedelta(hours=1) / resolution
                ) - soc_at_start[d] * (timedelta(hours=1) / resolution)

                commitment = StockCommitment(
                    name="any soc minima",
                    quantity=soc_minima_d,
                    # negative price because breaching in the downwards (shortage) direction is penalized
                    downwards_deviation_price=-any_soc_minima_breach_price,
                    index=index,
                    _type="any",
                    device=d,
                    stock=device_stock_key.get(d),
                )
                commitments.append(commitment)

                commitment = StockCommitment(
                    name="all soc minima",
                    quantity=soc_minima_d,
                    # negative price because breaching in the downwards (shortage) direction is penalized
                    downwards_deviation_price=-all_soc_minima_breach_price,
                    index=index,
                    device=d,
                    stock=device_stock_key.get(d),
                )
                commitments.append(commitment)

                # soc-minima will become a soft constraint (modelled as stock commitments), so remove hard constraint
                soc_minima[d] = None

            if (
                soc_maxima_breach_price is not None
                and soc_maxima[d] is not None
                and self._soc_relaxation_applies_to(device_stock_key.get(d), sensor_d)
            ):
                any_soc_maxima_breach_price = get_continuous_series_sensor_or_quantity(
                    variable_quantity=soc_maxima_breach_price,
                    unit=self.flex_context["shared_currency_unit"] + "/MWh",
                    query_window=(start + resolution, end + resolution),
                    resolution=resolution,
                    beliefs_before=belief_time,
                    fill_sides=True,
                ).shift(-1, freq=resolution)
                all_soc_maxima_breach_price = get_continuous_series_sensor_or_quantity(
                    variable_quantity=soc_maxima_breach_price,
                    unit=self.flex_context["shared_currency_unit"]
                    + "/MWh*h",  # from EUR/MWh² to EUR/MWh/resolution
                    query_window=(start + resolution, end + resolution),
                    resolution=resolution,
                    beliefs_before=belief_time,
                    fill_sides=True,
                ).shift(-1, freq=resolution)
                # Set up commitments DataFrame
                # soc_maxima_d is a temp variable because add_storage_constraints can't deal with Series yet
                soc_maxima_d = get_continuous_series_sensor_or_quantity(
                    variable_quantity=soc_maxima[d],
                    unit="MWh",
                    query_window=(start + resolution, end + resolution),
                    resolution=resolution,
                    beliefs_before=belief_time,
                    as_instantaneous_events=True,
                    resolve_overlaps="min",
                )
                # shift soc maxima by one resolution (they define a state at a certain time,
                # while the commitment defines what the total stock should be at the end of a time slot,
                # where the time slot is indexed by its starting time)
                soc_maxima_d = soc_maxima_d.shift(-1, freq=resolution) * (
                    timedelta(hours=1) / resolution
                ) - soc_at_start[d] * (timedelta(hours=1) / resolution)

                commitment = StockCommitment(
                    name="any soc maxima",
                    quantity=soc_maxima_d,
                    # positive price because breaching in the upwards (surplus) direction is penalized
                    upwards_deviation_price=any_soc_maxima_breach_price,
                    index=index,
                    _type="any",
                    device=d,
                    stock=device_stock_key.get(d),
                )
                commitments.append(commitment)

                commitment = StockCommitment(
                    name="all soc maxima",
                    quantity=soc_maxima_d,
                    # positive price because breaching in the upwards (surplus) direction is penalized
                    upwards_deviation_price=all_soc_maxima_breach_price,
                    index=index,
                    device=d,
                    stock=device_stock_key.get(d),
                )
                commitments.append(commitment)

                # soc-maxima will become a soft constraint (modelled as stock commitments), so remove hard constraint
                soc_maxima[d] = None

            # A soc target is a two-sided constraint: falling short of it is a shortage
            # (priced like a soc-minima breach) and overshooting it is a surplus (priced
            # like a soc-maxima breach). We therefore relax targets only when both breach
            # prices are available, which is the case whenever SoC relaxation is on, since
            # the two default prices are filled in as a pair.
            if (
                soc_minima_breach_price is not None
                and soc_maxima_breach_price is not None
                and soc_targets[d] is not None
                and soc_at_start[d] is not None
                and self._soc_relaxation_applies_to(device_stock_key.get(d), sensor_d)
            ):
                any_soc_target_shortage_price = (
                    get_continuous_series_sensor_or_quantity(
                        variable_quantity=soc_minima_breach_price,
                        unit=self.flex_context["shared_currency_unit"] + "/MWh",
                        query_window=(start + resolution, end + resolution),
                        resolution=resolution,
                        beliefs_before=belief_time,
                        fill_sides=True,
                    ).shift(-1, freq=resolution)
                )
                all_soc_target_shortage_price = (
                    get_continuous_series_sensor_or_quantity(
                        variable_quantity=soc_minima_breach_price,
                        unit=self.flex_context["shared_currency_unit"]
                        + "/MWh*h",  # from EUR/MWh² to EUR/MWh/resolution
                        query_window=(start + resolution, end + resolution),
                        resolution=resolution,
                        beliefs_before=belief_time,
                        fill_sides=True,
                    ).shift(-1, freq=resolution)
                )
                any_soc_target_surplus_price = get_continuous_series_sensor_or_quantity(
                    variable_quantity=soc_maxima_breach_price,
                    unit=self.flex_context["shared_currency_unit"] + "/MWh",
                    query_window=(start + resolution, end + resolution),
                    resolution=resolution,
                    beliefs_before=belief_time,
                    fill_sides=True,
                ).shift(-1, freq=resolution)
                all_soc_target_surplus_price = get_continuous_series_sensor_or_quantity(
                    variable_quantity=soc_maxima_breach_price,
                    unit=self.flex_context["shared_currency_unit"]
                    + "/MWh*h",  # from EUR/MWh² to EUR/MWh/resolution
                    query_window=(start + resolution, end + resolution),
                    resolution=resolution,
                    beliefs_before=belief_time,
                    fill_sides=True,
                ).shift(-1, freq=resolution)
                # Set up commitments DataFrame
                # soc_targets_d is a temp variable because add_storage_constraints can't deal with Series yet
                soc_targets_d = get_continuous_series_sensor_or_quantity(
                    variable_quantity=soc_targets[d],
                    unit="MWh",
                    query_window=(start + resolution, end + resolution),
                    resolution=resolution,
                    beliefs_before=belief_time,
                    as_instantaneous_events=True,
                    resolve_overlaps="first",
                )
                # shift soc targets by one resolution (they define a state at a certain time,
                # while the commitment defines what the total stock should be at the end of a time slot,
                # where the time slot is indexed by its starting time)
                soc_targets_d = soc_targets_d.shift(-1, freq=resolution) * (
                    timedelta(hours=1) / resolution
                ) - soc_at_start[d] * (timedelta(hours=1) / resolution)

                commitment = StockCommitment(
                    name="any soc targets",
                    quantity=soc_targets_d,
                    # negative price because breaching in the downwards (shortage) direction is penalized
                    downwards_deviation_price=-any_soc_target_shortage_price,
                    # positive price because breaching in the upwards (surplus) direction is penalized
                    upwards_deviation_price=any_soc_target_surplus_price,
                    index=index,
                    _type="any",
                    device=d,
                    stock=device_stock_key.get(d),
                )
                commitments.append(commitment)

                commitment = StockCommitment(
                    name="all soc targets",
                    quantity=soc_targets_d,
                    # negative price because breaching in the downwards (shortage) direction is penalized
                    downwards_deviation_price=-all_soc_target_shortage_price,
                    # positive price because breaching in the upwards (surplus) direction is penalized
                    upwards_deviation_price=all_soc_target_surplus_price,
                    index=index,
                    device=d,
                    stock=device_stock_key.get(d),
                )
                commitments.append(commitment)

                # soc-targets will become a soft constraint (modelled as stock commitments), so remove hard constraint
                soc_targets[d] = None

            # only apply SOC constraints to the first device of a shared stock
            apply_soc_constraints = True
            for stock_id, devices in self.stock_groups.items():
                if d in devices and d != devices[0]:
                    apply_soc_constraints = False
                    break

            validate_stock_constraints = not skip_validation
            if soc_at_start[d] is not None and apply_soc_constraints:
                storage_constraints = add_storage_constraints(
                    start,
                    end,
                    resolution,
                    soc_at_start[d],
                    soc_targets[d],
                    soc_maxima[d],
                    soc_minima[d],
                    soc_max[d],
                    soc_min[d],
                )
                for column in ("equals", "min", "max"):
                    device_constraints[d][column] = storage_constraints[column]
                device_constraints[d].attrs["reaction_stock_limits"] = (
                    add_storage_constraints(
                        start,
                        end,
                        resolution,
                        soc_at_start[d],
                        *unrelaxed_soc_limits,
                        soc_max[d],
                        soc_min[d],
                    )[["equals", "min", "max"]]
                )
            else:
                # No need to validate non-existing storage constraints for this device.
                # Only skip them for this device; other devices must still be validated.
                validate_stock_constraints = False

            all_stock_delta = []

            for is_usage, soc_delta in zip([False, True], [soc_gain[d], soc_usage[d]]):
                if soc_delta is None:
                    # Try to get fallback
                    soc_delta = [None]

                for component in soc_delta:
                    stock_delta_series = get_continuous_series_sensor_or_quantity(
                        variable_quantity=component,
                        unit="MW",
                        query_window=(start, end),
                        resolution=resolution,
                        beliefs_before=belief_time,
                    )

                    # example: 4 MW sustained over 15 minutes gives 1 MWh
                    stock_delta_series *= resolution / timedelta(
                        hours=1
                    )  # MW -> MWh / resolution

                    if is_usage:
                        stock_delta_series *= -1

                    all_stock_delta.append(stock_delta_series)

            if len(all_stock_delta) > 0:
                all_stock_delta = pd.concat(all_stock_delta, axis=1)

                device_constraints[d]["stock delta"] = all_stock_delta.sum(axis=1)
                device_constraints[d]["stock delta"] *= timedelta(hours=1) / resolution

            # Let the scheduler leave part of a forecast soc-usage or soc-gain unapplied, at a price,
            # rather than fail when the forecast outruns what the device can deliver.
            soc_delta_breach_price = self._soc_breach_price(
                commodity_contexts,
                inventory.by_index(d).commodity,
                flex_model[d],
                "soc_delta_breach_price",
            )
            if (
                soc_delta_breach_price is not None
                and (soc_gain[d] is not None or soc_usage[d] is not None)
                and self._soc_relaxation_applies_to(device_stock_key.get(d), sensor_d)
            ):
                device_constraints[d]["stock delta breach price"] = (
                    get_continuous_series_sensor_or_quantity(
                        variable_quantity=soc_delta_breach_price,
                        unit=self.flex_context["shared_currency_unit"] + "/MWh",
                        query_window=(start, end),
                        resolution=resolution,
                        beliefs_before=belief_time,
                        fill_sides=True,
                    )
                )

            device_constraints[d]["derivative down efficiency"] = (
                discharging_efficiency[d]
            )
            device_constraints[d]["derivative up efficiency"] = charging_efficiency[d]

            # Apply storage efficiency (accounts for losses over time)
            if isinstance(
                storage_efficiency[d], (ur.Quantity, Sensor, SensorReference)
            ):
                device_constraints[d]["efficiency"] = (
                    get_continuous_series_sensor_or_quantity(
                        variable_quantity=storage_efficiency[d],
                        unit="dimensionless",
                        query_window=(start, end),
                        resolution=resolution,
                        beliefs_before=belief_time,
                        max_value=1,
                    )
                    .astype(float)
                    .fillna(1.0)
                    .clip(lower=0.0, upper=1.0)
                )
            elif storage_efficiency[d] is not None:
                device_constraints[d]["efficiency"] = storage_efficiency[d]

            # Convert efficiency from sensor resolution to scheduling resolution,
            # taking a calendar day to be 24 hours, as the efficiency of a day does not say how long that day was.
            if device_constraints[d]["efficiency"].dropna().eq(1).all():
                # Only missing or unit efficiency; no resampling needed.
                pass
            elif isinstance(storage_efficiency[d], (Sensor, SensorReference)):
                # Resample from the resolution of the storage-efficiency sensor
                device_constraints[d]["efficiency"] **= resolution / typical_length(
                    storage_efficiency[d].event_resolution
                )
            elif sensor_d is not None and sensor_d.event_resolution != timedelta(0):
                # Resample from the resolution of the power sensor
                device_constraints[d]["efficiency"] **= resolution / typical_length(
                    sensor_d.event_resolution
                )
            elif isinstance(consumption[d], (Sensor, SensorReference)) and consumption[
                d
            ].event_resolution != timedelta(0):
                # Resample from the resolution of the consumption sensor
                device_constraints[d]["efficiency"] **= resolution / typical_length(
                    consumption[d].event_resolution
                )
            elif isinstance(production[d], (Sensor, SensorReference)) and production[
                d
            ].event_resolution != timedelta(0):
                # Resample from the resolution of the production sensor
                device_constraints[d]["efficiency"] **= resolution / typical_length(
                    production[d].event_resolution
                )
            else:
                raise ValueError(
                    "The storage-efficiency cannot be interpreted without a resolution. "
                    "Record the storage-efficiency on a sensor instead (with a non-zero resolution) and then reference that sensor in the flex-model. "
                    "Alternatively, set the consumption or production field in the flex-model to reference a sensor, "
                    "and the scheduler will assume their resolution is the one to use.",
                )

            # check that device constraints are fulfilled
            if not skip_validation:
                constraint_violations = validate_power_constraints(
                    constraints=device_constraints[d],
                )
                if validate_stock_constraints:
                    constraint_violations += validate_storage_constraints(
                        constraints=device_constraints[d],
                        soc_at_start=soc_at_start[d],
                        soc_min=soc_min[d],
                        soc_max=soc_max[d],
                        resolution=resolution,
                    )

                if len(constraint_violations) > 0:
                    # TODO: include hints from constraint_violations into the error message
                    message = create_constraint_violations_message(
                        constraint_violations
                    )
                    raise ValueError(
                        "The input data yields an infeasible problem. Constraint validation has found the following issues:\n"
                        + message
                    )

        # --- apply shared stock groups
        # Store original stock_delta values for use in _build_soc_schedule
        original_stock_deltas = [
            device_constraints[d]["stock delta"].copy()
            for d in range(len(device_constraints))
        ]

        if hasattr(self, "stock_groups") and self.stock_groups:
            for stock_id, devices in self.stock_groups.items():

                if len(devices) <= 1:
                    continue

                d0 = devices[0]

                # Combine all stock_deltas on the primary device
                # This ensures the optimizer sees a single shared stock
                combined_delta = sum(
                    device_constraints[d]["stock delta"] for d in devices
                )
                device_constraints[d0]["stock delta"] = combined_delta

                # The combined stock delta can be left partly unapplied if any of its contributions could be, at the highest of their prices.
                breach_prices = [
                    device_constraints[d]["stock delta breach price"]
                    for d in devices
                    if "stock delta breach price" in device_constraints[d].columns
                ]
                if breach_prices:
                    device_constraints[d0]["stock delta breach price"] = pd.concat(
                        breach_prices, axis=1
                    ).max(axis=1)

                # Secondary devices: zero out stock_delta (it's now in primary) but keep power contribution
                for d in devices[1:]:
                    # Zero out stock_delta since it's now in primary device's combined_delta
                    device_constraints[d]["stock delta"] = 0
                    if "stock delta breach price" in device_constraints[d].columns:
                        device_constraints[d]["stock delta breach price"] = np.nan

                    # disable stock bounds for secondary devices
                    device_constraints[d]["equals"] = np.nan
                    device_constraints[d]["min"] = np.nan
                    device_constraints[d]["max"] = np.nan

        # Store original stock_deltas for use in _build_soc_schedule
        self.original_stock_deltas = original_stock_deltas
        # Device indices each EMS constraint DataFrame applies to (one group per commodity).
        self.ems_constraint_groups = ems_constraint_groups
        self.ems_constraint_shares = ems_constraint_shares
        self.ems_constraint_group_labels = ems_constraint_group_labels
        commitments += self._value_stocks_at_end(
            start,
            end,
            resolution,
            belief_time,
            soc_at_start,
            device_constraints,
            ems_constraints,
            commitments,
            energy_prices,
        )
        return (
            sensors,
            start,
            end,
            resolution,
            soc_at_start,
            device_constraints,
            ems_constraints,
            commitments,
        )

    @staticmethod
    def _partial_shares(shares: dict[int, float]) -> dict[int, float] | None:
        """The given shares of a group's devices, or None where every device counts in full."""
        return shares if any(share != 1 for share in shares.values()) else None

    def _value_stocks_at_end(
        self,
        start: pd.Timestamp,
        end: pd.Timestamp,
        resolution: timedelta,
        belief_time: datetime | None,
        soc_at_start: list[float | None],
        device_constraints: list[pd.DataFrame],
        ems_constraints: list[pd.DataFrame],
        commitments: list[FlowCommitment | StockCommitment],
        energy_prices: dict[str, tuple],
    ) -> list[StockCommitment]:
        """Value the energy left in each stock at the end of the schedule, so the schedule does not sell or use it all just because it ends.

        See the ``end_value`` module for how the values come about.

        :param soc_at_start:  per device, the starting stock in MWh (set for the first device of each stock only).
        :param energy_prices: per commodity with energy prices, the consumption price and the production price, as given in the flex-context.
        """
        self.stock_values = []
        clock = TypicalClock(end, pd.Timedelta(resolution))
        after = (end, end + clock.number_of_steps * clock.step)
        currency = self.flex_context["shared_currency_unit"]

        def price_after(price) -> np.ndarray:
            return clock.continue_known(
                get_continuous_series_sensor_or_quantity(
                    variable_quantity=price,
                    unit=currency + "/MWh",
                    query_window=(end - clock.steps_per_day * clock.step, after[1]),
                    resolution=resolution,
                    beliefs_before=belief_time,
                )
            )

        def levels_after(soc_values, how: str) -> np.ndarray:
            """The limits on the stock at the end of each step after the schedule."""
            if soc_values is None or isinstance(soc_values, pd.Series):
                return np.full(clock.number_of_steps, np.nan)
            values = get_continuous_series_sensor_or_quantity(
                variable_quantity=soc_values,
                unit="MWh",
                query_window=(after[0] + resolution, after[1] + resolution),
                resolution=resolution,
                beliefs_before=belief_time,
                as_instantaneous_events=True,
                resolve_overlaps=how,
            ).to_numpy(dtype=float)
            steps = values.reshape(clock.number_of_steps, clock.slots_per_step)
            return getattr(np, f"f{how}").reduce(steps, axis=1)

        slots_per_hour = timedelta(hours=1) / resolution
        bounds, bounds_after, modes_after = typical_bounds(device_constraints, clock)
        stocks = {}
        changeable = {}
        for stock_key, devices in self.stock_groups.items():
            d0 = devices[0]
            if soc_at_start[d0] is None:
                continue
            stock_model = self.stock_models.get(stock_key) or {}
            low, high = reachable_levels(
                soc_at_start[d0], devices, bounds, 1 / slots_per_hour
            )
            soc_min = stock_model.get("soc_min")
            soc_max = stock_model.get("soc_max")
            if soc_min is None:
                soc_min = default_soc_min(stock_model)
            soc_min = -np.inf if soc_min is None else soc_min
            soc_max = np.inf if soc_max is None else soc_max
            targets = stock_model.get("soc_targets")
            stocks[stock_key] = TypicalStock(
                devices=devices,
                level_min=max(low, soc_min),
                level_max=min(high, soc_max),
                minima=np.fmax.reduce(
                    [
                        np.full(clock.number_of_steps, soc_min),
                        levels_after(stock_model.get("soc_minima"), "max"),
                        levels_after(targets, "max"),
                    ]
                ),
                maxima=np.fmin.reduce(
                    [
                        np.full(clock.number_of_steps, soc_max),
                        levels_after(stock_model.get("soc_maxima"), "min"),
                        levels_after(targets, "min"),
                    ]
                ),
            )
            stock = stocks[stock_key]
            if not np.isfinite([stock.level_min, stock.level_max]).all():
                # Without limits on the stock or on the power of its devices, there is no telling what more of it is worth.
                stocks.pop(stock_key)
            elif stock.level_max - stock.level_min > 1e-9:
                changeable[stock_key] = d0
            else:
                stock.level_max = stock.level_min
        if not changeable:
            return []

        prices_after = {
            commodity: (price_after(consumption_price), price_after(production_price))
            for commodity, (
                consumption_price,
                production_price,
            ) in energy_prices.items()
        }
        max_price = max(
            (
                np.nanmax(np.abs(p), initial=0)
                for ps in prices_after.values()
                for p in ps
            ),
            default=0,
        )
        if max_price == 0:
            # Energy costs nothing after the schedule.
            return []
        breach_price = RELATIVE_BREACH_PRICE * max_price

        values = value_stocks(
            TypicalPeriod(
                step=clock.hours,
                breach_price=breach_price,
                bounds=bounds_after,
                stocks=stocks,
                deviations=typical_deviations(
                    commitments,
                    clock,
                    self.device_inventory.commodity_to_devices,
                    breach_price,
                    prices_after,
                ),
                power_limits=[
                    (
                        devices,
                        clock.repeat_last_day(constraints["derivative min"]),
                        clock.repeat_last_day(constraints["derivative max"]),
                        shares,
                    )
                    for devices, constraints, shares in zip(
                        self.ems_constraint_groups,
                        ems_constraints,
                        self.ems_constraint_shares,
                    )
                ],
                coupling_groups=self.coupling_groups,
                balance_groups=self.balance_groups,
                modes=modes_after,
            )
        )
        if values is None:
            current_app.logger.warning(
                "Could not determine what the energy left in storage at the end of the schedule is worth, so the schedule gives it no value."
            )
            return []
        self.stock_values = [
            self._describe_stock_value(stock_key, d0, *values[stock_key])
            for stock_key, d0 in changeable.items()
        ]
        index = initialize_index(start, end, resolution)
        return [
            commitment
            for stock_key, d0 in changeable.items()
            for commitment in stock_value_commitments(
                stock_key, d0, soc_at_start[d0], *values[stock_key], index=index
            )
        ]

    def _describe_stock_value(
        self, stock_key: int, d0: int, breakpoints: np.ndarray, values: np.ndarray
    ) -> dict:
        """What the energy left in a stock is worth per kWh, for each range of fill levels, as reported with the schedule.

        :param stock_key:   The key of the stock.
        :param d0:          The first device of the stock.
        :param breakpoints: The fill levels between which each value applies, in MWh.
        :param values:      The value of each range, per MWh.
        """
        currency = self.flex_context["shared_currency_unit"]
        asset = self.device_inventory.devices[d0].asset
        # Synthetic keys, of stocks without a state-of-charge sensor, are negative.
        sensor_id = stock_key if stock_key >= 0 else None
        # Neighbouring ranges of the same value count as one.
        ranges: list[list[float]] = []
        for low, high, value in zip(breakpoints, breakpoints[1:], values):
            low, high = (round(float(level) * 1000, 6) for level in (low, high))
            value = round(float(value) / 1000, 6)
            if ranges and ranges[-1][2] == value:
                ranges[-1][1] = high
            else:
                ranges.append([low, high, value])
        return {
            "asset": asset.id if asset is not None else None,
            "state-of-charge": {"sensor": sensor_id} if sensor_id is not None else None,
            "values": [
                {
                    "from": f"{low:.10g} kWh",
                    "to": f"{high:.10g} kWh",
                    "value": f"{value:.10g} {currency}/kWh",
                }
                for low, high, value in ranges
            ],
        }

    def _resolve_commitment_scope(
        self, scoped_sensors, scoped_group
    ) -> tuple[list[int], str]:
        """Resolve a scoped commitment's device set to canonical solver indices.

        Both scopes include a device whether it is flexible or inflexible:
        a ``group`` scope yields the group's (leaf) members,
        and a ``sensors`` scope yields the devices recording the listed power sensors.
        So listing a group's member sensors resolves to the same set as scoping by that group.
        Canonical indices always come from the device inventory,
        never from re-enumerating raw flex-model lists.

        The commitment then binds the *net signed* aggregate of these devices' flow (consumption positive, production negative),
        so consumers add, producers subtract, and any inflexible (fixed) member contributes its fixed signed power.
        Under a ``group`` scope, a device that belongs to the group for a share of its power contributes that share (see :meth:`_build_scoped_commitment`),
        whereas a device listed under ``sensors`` always contributes its full power.

        :returns: A ``(sorted device indices, human-readable scope description)`` pair.
        """
        if scoped_group is not None:
            group_key = resolve_group_reference(scoped_group)
            scoped_devices = sorted(
                self.device_inventory.group_to_devices.get(group_key, [])
            )
            description = (
                f"group {group_key_label(group_key)}"
                if group_key is not None
                else "an unresolved group reference"
            )
            return scoped_devices, description
        scoped_sensor_ids = {
            sensor.id if hasattr(sensor, "id") else sensor for sensor in scoped_sensors
        }
        scoped_devices = sorted(
            device.index
            for sensor_id in scoped_sensor_ids
            for device in self.device_inventory.scheduled_devices_by_sensor_id(
                sensor_id
            )
        )
        return scoped_devices, f"sensors {sorted(scoped_sensor_ids)}"

    def _build_scoped_commitment(
        self, commitment_spec, scoped_sensors, scoped_group, commitment_index
    ) -> "FlowCommitment | None":
        """Build one aggregate-flow FlowCommitment for a scoped commitment.

        Returns None (logged) when the scope matches no device in the flex-model,
        so the commitment binds nothing rather than failing the whole schedule.

        :raises ValueError: When the scoped devices span more than one commodity.
        """
        scoped_devices, scope_description = self._resolve_commitment_scope(
            scoped_sensors, scoped_group
        )
        if not scoped_devices:
            current_app.logger.warning(
                f"Commitment '{commitment_spec.get('name')}' is scoped to"
                f" {scope_description}, none of which appear in the flex-model."
                " This commitment will not bind any device."
            )
            return None
        commodities = {
            self.device_inventory.by_index(d).commodity for d in scoped_devices
        }
        if len(commodities) > 1:
            raise ValueError(
                f"Commitment '{commitment_spec.get('name')}' is scoped to devices of"
                f" more than one commodity ({sorted(commodities)}); a commitment binds"
                " the aggregate flow of a single commodity."
            )
        # A scoped commitment's commodity is defined by its scope,
        # so pin it to the scoped devices' (single) commodity;
        # otherwise the commitment keeps the schema's electricity default (or a mismatching explicit value),
        # and its cost would be misattributed to the wrong commodity.
        commitment_spec["commodity"] = next(iter(commodities))
        index = commitment_spec["index"]
        # device_group maps device index -> group label;
        # one shared label makes the engine bind the aggregate flow.
        # The label is unique per commitment, so two scoped commitments never merge, even if they share a name.
        group_label = f"scoped-commitment-{commitment_index}"
        # Scoped by group, the commitment binds the group's flow, in which each member counts for its share.
        device_share = (
            self._partial_shares(
                self.device_inventory.group_device_shares[
                    resolve_group_reference(scoped_group)
                ]
            )
            if scoped_group is not None
            else None
        )
        return FlowCommitment(
            device_share=device_share,
            device=pd.Series([scoped_devices] * len(index), index=index),
            device_group=pd.Series({d: group_label for d in scoped_devices}),
            provenance="custom",
            **commitment_spec,
        )

    def convert_to_commitments(
        self,
        **timing_kwargs,
    ) -> list[FlowCommitment | StockCommitment]:
        """Convert list of commitment specifications (dicts) to a list of FlowCommitments.

        Commitments are collected from the top-level flex-context and from each
        commodity context; a commitment within a commodity context always binds that
        context's commodity (matching how the UI editor scopes commitments per
        commodity tab).

        An unscoped commitment binds the aggregate flow of all its commodity's devices;
        a scoped commitment (a ``sensors`` list or ``group`` reference) binds a subset.
        Device indices come from the device inventory, never from the raw flex-model list.

        User-given commitment names are kept as is, but the resulting commitments are
        tagged with provenance "custom", so cost reporting can tell them apart from the
        commitments the scheduler sets up internally (e.g. "electricity net energy").
        """
        commitment_specs = [
            dict(spec) for spec in self.flex_context.get("commitments", []) or []
        ]
        for commodity_context in self.flex_context.get("commodity_contexts", []):
            for spec in commodity_context.get("commitments", []) or []:
                spec = dict(spec)
                # A commitment in a commodity context binds that commodity
                # (overriding the schema's electricity default on the field).
                spec["commodity"] = commodity_context.get("commodity", "electricity")
                commitment_specs.append(spec)
        if len(commitment_specs) == 0:
            return []

        start, end = timing_kwargs["query_window"]
        price_unit = self.flex_context["shared_currency_unit"] + "/MW"
        commitments = []
        # The specs were copied above, so converting (which pops fields) does not
        # mutate self.flex_context and repeated conversions see the original specs.
        for commitment_index, commitment_spec in enumerate(commitment_specs):

            # Convert baseline, up_price and down_price to pd.Series, then create FlowCommitment
            if "up_price" in commitment_spec:
                commitment_spec["upwards_deviation_price"] = (
                    get_continuous_series_sensor_or_quantity(
                        variable_quantity=commitment_spec.pop("up_price"),
                        unit=price_unit,
                        **timing_kwargs,
                    )
                )
            if "down_price" in commitment_spec:
                commitment_spec["downwards_deviation_price"] = (
                    get_continuous_series_sensor_or_quantity(
                        variable_quantity=commitment_spec.pop("down_price"),
                        unit=price_unit,
                        **timing_kwargs,
                    )
                )
            if "baseline" in commitment_spec:
                commitment_spec["quantity"] = get_continuous_series_sensor_or_quantity(
                    variable_quantity=commitment_spec.pop("baseline"),
                    unit="MW",
                    **timing_kwargs,
                )
            commitment_spec["index"] = initialize_index(
                start, end, timing_kwargs["resolution"]
            )
            commitment_commodity = commitment_spec.get("commodity", "electricity")

            # A commitment scoped to a subset of devices binds the *aggregate* flow of those devices as one commitment,
            # rather than each device separately.
            # The scope is given either as a raw list of power `sensors` (a cherry-pick that may span electrical groups,
            # e.g. an aFRR band on a site's e-heaters),
            # or as a `group` reference (the members of an electrical group, reusing its already-resolved membership);
            # the schema allows at most one of the two.
            scoped_sensors = commitment_spec.pop("sensors", None)
            scoped_group = commitment_spec.pop("group", None)
            if scoped_sensors is not None or scoped_group is not None:
                scoped = self._build_scoped_commitment(
                    commitment_spec, scoped_sensors, scoped_group, commitment_index
                )
                if scoped is not None:
                    commitments.append(scoped)
                continue
            # A regular (unscoped) commitment binds the *aggregate* flow of all the commitment commodity's devices as one commitment (issue #2379),
            # mirroring the internal "<commodity> net energy" commitment.
            # Device indices come from the device inventory (canonical, and including the commodity's inflexible devices),
            # never from re-enumerating the raw flex-model list.
            commodity_devices = self.device_inventory.commodity_to_devices.get(
                commitment_commodity, []
            )
            if not commodity_devices:
                current_app.logger.warning(
                    f"Commitment '{commitment_spec.get('name')}' has commodity"
                    f" '{commitment_commodity}', which matches none of the devices"
                    " in the flex-model. This commitment will not bind any device"
                    " (check for a typo in the commitment's `commodity` field, or in"
                    " a device's `commodity` field in the flex-model)."
                )
                continue
            index = commitment_spec["index"]
            commitments.append(
                FlowCommitment(
                    device=pd.Series(
                        [tuple(commodity_devices)] * len(index),
                        index=index,
                        name="device",
                    ),
                    device_group=commitment_commodity,
                    provenance="custom",
                    **commitment_spec,
                )
            )

        return commitments

    def resolve_flex_config(self) -> dict:
        """A storage scheduler also reads flex config from the asset tree, so merge that in before recording it.

        Without this, the data source would describe only what the trigger message said,
        which for a minimal trigger message is next to nothing.
        """
        self.collect_flex_config()
        return super().resolve_flex_config()

    def deserialize_flex_config(self):
        """
        Deserialize storage flex model and the flex context against schemas.
        Before that, we fill in values from wider context, if possible.
        Mostly, we allow several fields to come from sensor attributes.
        TODO: this work could maybe go to the schema as a pre-load hook (if we pass in the sensor to schema initialization)

        Note: Before we apply the flex config schemas, we need to use the flex config identifiers with hyphens,
              (this is how they are represented to outside, e.g. by the API), after deserialization
              we use internal schema names (with underscores).
        """
        if self.flex_model is None:
            self.flex_model = {}

        self.collect_flex_config()
        if self.flex_context is None:
            self.flex_context = {}
        #: Stock keys of stocks whose off-tick SoC constraints triggered automatic
        #: relaxation (None marks an entry whose stock key cannot be resolved from
        #: its serialized form, e.g. a state-of-charge time series).
        self.off_tick_stock_keys: set = set()
        #: Whether SoC constraint softening should apply only to those devices
        #: (True when relaxation was enabled purely because of off-tick projection).
        self.scope_soc_relaxation_to_off_tick_devices: bool = False
        # The flex-model is deserialized first, because off-tick SoC constraints
        # may enable relax-soc-constraints on the still-serialized flex-context.
        self._deserialize_flex_model()
        self._deserialize_flex_context()

        # Classify all flex-model entries (and the flex-context's inflexible devices)
        # once; scheduling and result mapping rely on this inventory for device
        # identity and canonical device indices.
        self.device_inventory = DeviceInventory.from_flex_config(
            self.flex_model, self.flex_context, sensor=self.sensor
        )
        self._warn_about_ignored_entries()
        self._validate_priorities()

    def _warn_about_ignored_entries(self) -> None:
        """Tell which flex-model entries take no part in the schedule, as they name nothing to record it on, or are a group without devices."""
        for entry in self.device_inventory.ignored_entries:
            name = (
                f"asset '{entry.asset.name}' (ID {entry.asset.id})"
                if entry.asset is not None
                else "an unnamed asset"
            )
            current_app.logger.warning(
                f"The flex-model of {name} takes no part in the schedule: it is a group without devices,"
                " or it names no sensor to record a schedule on (`sensor`, `consumption`, `production` or `state-of-charge`)."
            )

    def _deserialize_flex_context(self):
        if isinstance(self.flex_context, dict):
            # Load the one flex-context for electricity
            self.flex_context = FlexContextSchema().load(self.flex_context)
        elif isinstance(self.flex_context, list):
            # Load each flex-context per commodity
            for g, commodity_flex_context in enumerate(self.flex_context):
                self.flex_context[g] = CommodityFlexContextSchema().load(
                    commodity_flex_context
                )

            # Ensure all flex-contexts share the same currency unit. Contexts with
            # no user-given price fields at all (shared_currency_unit_is_default)
            # only carry a fallback "EUR" currency, which isn't a real constraint,
            # so they're skipped here and instead backfilled below, once a real
            # portfolio currency is known.
            shared_currency_unit = None
            default_currency_contexts = []
            for commodity_flex_context in self.flex_context:
                if commodity_flex_context.get("shared_currency_unit_is_default"):
                    default_currency_contexts.append(commodity_flex_context)
                    continue
                context_currency_unit = commodity_flex_context["shared_currency_unit"]
                if shared_currency_unit is None:
                    shared_currency_unit = context_currency_unit
                elif not units_are_convertible(
                    context_currency_unit, shared_currency_unit
                ):
                    raise ValidationError(
                        f"All prices in the flex-context must share the same currency unit (in this case: '{shared_currency_unit}')."
                    )

            # Let price-free contexts inherit the portfolio's actual currency,
            # where determinable (i.e. when at least one other context set one).
            if shared_currency_unit is not None:
                for commodity_flex_context in default_currency_contexts:
                    SharedSchema._rebase_default_context_currency(
                        commodity_flex_context, shared_currency_unit
                    )
            elif default_currency_contexts:
                # No context anywhere gave an explicit price: fall back to the
                # (shared) default currency already stamped on each of them.
                shared_currency_unit = default_currency_contexts[0][
                    "shared_currency_unit"
                ]

            # Each commodity context gets the default breach prices of the constraints it asks to relax, like it does in FlexContextSchema.check_prices.
            # (A scheduler normally reaches this branch only if it skips collect_flex_config, which turns a list into a dict.)
            schema = CommodityFlexContextSchema()
            for commodity_flex_context in self.flex_context:
                if is_currency_unit(commodity_flex_context["shared_currency_unit"]):
                    schema.set_default_breach_prices_where_relaxed(
                        commodity_flex_context
                    )

            # Nest the flex-contexts per commodity under the commodity_contexts field
            self.flex_context = dict(
                commodity_contexts=self.flex_context,
                shared_currency_unit=shared_currency_unit,
            )
        else:
            raise TypeError(
                f"Unsupported type of flex-context: '{type(self.flex_context)}'"
            )

    def _deserialize_flex_model(self):
        if isinstance(self.flex_model, dict):
            if self.sensor.generic_asset.asset_type.name in storage_asset_types:
                self.ensure_soc_at_start()

            self._possibly_relax_off_tick_soc_constraints(
                self.flex_model, sensor=self.sensor, power_sensor=self.sensor
            )

            # Now it's time to check if our flex configuration holds up to schemas
            schema = StorageFlexModelSchema(
                start=self.start,
                sensor=self.sensor,
                default_soc_unit=self.flex_model.get("soc-unit"),
            )
            self.flex_model = schema.load(self.flex_model)

            # Extend schedule period in case a target exceeds its end
            self.possibly_extend_end(soc_targets=self.flex_model.get("soc_targets"))
        elif isinstance(self.flex_model, list):
            self.flex_model = MultiSensorFlexModelSchema(many=True).load(
                self.flex_model
            )
            for d, sensor_flex_model in enumerate(self.flex_model):
                state_of_charge = sensor_flex_model["sensor_flex_model"].get(
                    "state-of-charge"
                )
                # Only a sensor reference (a dict) carries a sensor id; a time series (a list) does not.
                soc_sensor_id = (
                    state_of_charge.get("sensor")
                    if isinstance(state_of_charge, dict)
                    else None
                )
                soc_sensor = None
                if soc_sensor_id is not None:
                    soc_sensor = Sensor.query.filter_by(id=soc_sensor_id).first()
                sensor_d = (
                    sensor_flex_model.get("sensor")
                    if sensor_flex_model.get("sensor") is not None
                    else soc_sensor
                )
                self._possibly_relax_off_tick_soc_constraints(
                    sensor_flex_model["sensor_flex_model"],
                    sensor=sensor_d,
                    power_sensor=sensor_flex_model.get("sensor"),
                )
                schema = StorageFlexModelSchema(
                    start=self.start,
                    sensor=sensor_d,
                    default_soc_unit=sensor_flex_model["sensor_flex_model"].get(
                        "soc-unit"
                    ),
                )
                self.flex_model[d] = schema.load(sensor_flex_model["sensor_flex_model"])
                self.flex_model[d]["sensor"] = sensor_flex_model.get("sensor")
                self.flex_model[d]["asset"] = sensor_flex_model.get("asset")

                # Extend schedule period in case a target exceeds its end
                self.possibly_extend_end(
                    soc_targets=self.flex_model[d].get("soc_targets"),
                    sensor=self.flex_model[d]["sensor"],
                )
        else:
            raise TypeError(
                f"Unsupported type of flex-model: '{type(self.flex_model)}'"
            )

        return self.flex_model

    def _possibly_relax_off_tick_soc_constraints(
        self,
        flex_model: dict,
        sensor: Sensor | None,
        power_sensor: Sensor | None = None,
    ) -> None:
        """Enable SoC constraint relaxation if the (serialized) flex-model contains off-tick SoC events.

        The detection uses the scheduler's actual resolution (falling back to the
        sensor's event resolution), matching the resolution later used to project
        off-tick SoC constraints onto the scheduling ticks.

        When relaxation is enabled purely because of off-tick projection (rather
        than by the user's own flex-context settings), softening is scoped to the
        stocks that actually use off-tick SoC constraints (tracked here by their
        stock key, so all devices sharing the stock are covered). An entry without
        a resolvable stock key is tracked by its power sensor instead (its stock
        gets a synthetic key only later, when the device inventory is built).
        """
        if not should_project_off_tick_soc_constraints(sensor):
            return
        resolution = get_soc_constraint_resolution(
            self.resolution, sensor, self.default_resolution
        )
        if flex_model_has_off_tick_soc_constraints(flex_model, resolution=resolution):
            stock_key = _resolve_stock_key(flex_model.get("state-of-charge"))
            if stock_key is None and power_sensor is not None:
                stock_key = ("sensor", power_sensor.id)
            self.off_tick_stock_keys.add(stock_key)
            self.scope_soc_relaxation_to_off_tick_devices = (
                not self._soc_relaxation_user_enabled()
            )
            self.enable_relax_soc_constraints()

    def _soc_relaxation_user_enabled(self) -> bool:
        """Whether the user's own (serialized) flex-context already softens SoC constraints.

        That is the case when any context defines a SoC breach price explicitly (also for one of its ``priorities``),
        sets ``relax-soc-constraints`` to ``True``, or leaves relaxation to the
        general ``relax-constraints`` flag (which defaults to ``True``).
        The top level only counts as a context when it serves as the electricity context,
        i.e. when no electricity context is listed (see `merge_flex_contexts`).
        """
        if isinstance(self.flex_context, dict):
            contexts = list(self.flex_context.get("commodities") or [])
            if not any(
                context.get("commodity", "electricity") == "electricity"
                for context in contexts
            ):
                contexts.insert(0, self.flex_context)
        elif isinstance(self.flex_context, list):
            contexts = self.flex_context
        else:
            return True
        for context in contexts:
            for priced in [context, *(context.get("priorities") or [])]:
                if (
                    priced.get("soc-minima-breach-price") is not None
                    or priced.get("soc-maxima-breach-price") is not None
                ):
                    return True
            if context.get("relax-soc-constraints") is True:
                return True
            if context.get("relax-soc-constraints") is None and context.get(
                "relax-constraints", True
            ):
                return True
        return False

    def _soc_breach_price(
        self,
        commodity_contexts: dict[str, dict],
        commodity: str,
        flex_model_d: dict,
        field: str,
    ):
        """Look up a SoC breach price for a device, in the context of its commodity.

        In order of precedence, the price comes from:

        1. the device's priority, if its flex-model names one, and the ``priorities`` of the device's commodity context set the price for it,
        2. the device's commodity context, which also holds the default breach prices, unless it keeps its SoC constraints hard.

        :param commodity_contexts:  The commodity contexts, as returned by `_get_commodity_contexts`.
        :param commodity:           The commodity of the device.
        :param flex_model_d:        The flex-model of the device.
        :param field:               One of "soc_minima_breach_price", "soc_maxima_breach_price" and "soc_delta_breach_price".
        :returns:                   The breach price, or None if the SoC constraints stay hard.
        """
        commodity_context = commodity_contexts.get(commodity, self.flex_context)
        priority = flex_model_d.get("priority")
        if priority is not None:
            for priority_context in commodity_context.get("priorities", []) or []:
                if priority_context["priority"] != priority:
                    continue
                if priority_context.get(field) is not None:
                    return priority_context[field]
                break
        return commodity_context.get(field)

    def _validate_priorities(self):
        """Check that each priority named in the flex-model is listed in the ``priorities`` of the device's commodity context.

        A misspelled priority would otherwise silently fall back to the breach prices of the commodity context.
        """
        commodity_contexts = self._get_commodity_contexts()
        for device in self.device_inventory.devices:
            priority = (device.flex_model or {}).get("priority")
            if priority is None:
                continue
            known_priorities = {
                priority_context["priority"]
                for priority_context in commodity_contexts.get(
                    device.commodity, {}
                ).get("priorities", [])
                or []
            }
            if priority not in known_priorities:
                listed = (
                    f"Listed priorities: {sorted(known_priorities)}."
                    if known_priorities
                    else "It lists no `priorities`."
                )
                raise ValidationError(
                    f"The flex-model names priority '{priority}', which is not listed in the `priorities` of the flex-context for {device.commodity}. {listed}",
                    field_name="priority",
                )

    def _soc_relaxation_applies_to(
        self, stock_key, sensor_d: Sensor | None = None
    ) -> bool:
        """Whether SoC constraint softening applies to the stock with this key.

        Softening applies to all stocks, unless relaxation was auto-enabled purely
        for off-tick SoC constraint projection, in which case it is scoped to the
        stocks that use off-tick SoC constraints (covering all devices sharing them).
        A stock tracked by power sensor (for lack of a resolvable stock key) is
        matched via the device's power sensor.
        """
        if not getattr(self, "scope_soc_relaxation_to_off_tick_devices", False):
            return True
        off_tick_stock_keys = getattr(self, "off_tick_stock_keys", set())
        if None in off_tick_stock_keys:
            # An entry with neither a resolvable stock key nor a power sensor
            # cannot be matched to a stock.
            return True
        if stock_key is not None and stock_key in off_tick_stock_keys:
            return True
        return sensor_d is not None and ("sensor", sensor_d.id) in off_tick_stock_keys

    def enable_relax_soc_constraints(self) -> None:
        """Relax SoC constraints when off-tick SoC events require scheduling-tick projection.

        Projection can add bounds (and stricter combinations of bounds), which could
        render the problem infeasible if they remain hard constraints. Therefore,
        ``relax-soc-constraints`` is enabled unless the user explicitly disabled it,
        in which case we respect that choice and only log a warning.
        """

        def _enable(context: dict) -> None:
            if context.get("relax-soc-constraints") is False:
                current_app.logger.warning(
                    "Off-tick SoC constraints are projected onto the scheduling ticks, "
                    "which can add bounds that render the scheduling problem infeasible, "
                    "but 'relax-soc-constraints' is explicitly disabled. "
                    "Keeping SoC constraints hard."
                )
                return
            if context.get("relax-soc-constraints") is not True:
                current_app.logger.info(
                    "Enabling 'relax-soc-constraints' because off-tick SoC constraints "
                    "are projected onto the scheduling ticks."
                )
            context["relax-soc-constraints"] = True

        if self.flex_context is None:
            self.flex_context = {}
        if isinstance(self.flex_context, dict):
            _enable(self.flex_context)
            for commodity_context in self.flex_context.get("commodities", []):
                _enable(commodity_context)
            return
        if isinstance(self.flex_context, list):
            for commodity_context in self.flex_context:
                _enable(commodity_context)

    def has_soc_at_start(self) -> bool:
        return (
            "soc-at-start" in self.flex_model
            and self.flex_model["soc-at-start"] is not None
        )

    @staticmethod
    def has_soc_at_start_in(flex_model: dict) -> bool:
        return "soc-at-start" in flex_model and flex_model["soc-at-start"] is not None

    def _record_soc_at_start_datetime(
        self, stock_key, soc_datetime: datetime | None
    ) -> None:
        """Remember at which time a stock's starting state of charge is actually known.

        Keyed by the stock key (a None key covers the single-sensor case where the
        stock key cannot be resolved, e.g. a state-of-charge time series). Used to
        project an off-tick starting SoC onto the next scheduling tick (see
        :func:`flexmeasures.data.models.planning.soc_projection.project_off_tick_soc_at_start`).
        """
        if soc_datetime is None:
            return
        if not hasattr(self, "soc_at_start_datetimes"):
            self.soc_at_start_datetimes: dict = {}
        self.soc_at_start_datetimes[stock_key] = soc_datetime

    def _get_soc_lookup_radius(
        self, sensor: Sensor | None = None, slack_steps: int = SOC_LOOKUP_STEPS
    ) -> timedelta:
        """Return the half-width of the SoC lookup interval.

        We search for a nearby SoC value in the interval
        ``[self.start - slack_steps * resolution, self.start + slack_steps * resolution]``.
        Using four resolution steps by default keeps the lookup tolerant to small timing
        offsets while still rejecting stale values. For example, a 15-minute
        resolution yields a 1-hour lookup radius.

        :param sensor:      Optional sensor whose resolution should be used.
        :param slack_steps: Number of resolution steps accepted on either side of the schedule start.
        :returns:           Half-width of the SoC lookup interval.
        """
        resolution = self.resolution
        if resolution is None and sensor is not None:
            resolution = to_scheduling_resolution(sensor.event_resolution)
        if resolution is None:
            resolution = self.default_resolution
        return soc_lookup_radius(resolution, slack_steps)

    def _get_soc_capacity_for_percent_conversion(
        self, flex_model: dict, sensor: Sensor | None = None
    ) -> str:
        """Return the capacity used to convert percentage-based SoC values.

        :param flex_model: Flex model containing the SoC configuration.
        :param sensor:     Optional scheduled power sensor whose asset can provide fallback capacity.
        :returns:          Capacity expressed in MWh.
        """
        soc_max = flex_model.get("soc-max")
        soc_unit = flex_model.get("soc-unit")
        capacity_sensor = sensor or self.sensor
        if soc_max is None and capacity_sensor is not None:
            soc_max = capacity_sensor.generic_asset.flex_model.get("soc-max")
        if soc_max is None and capacity_sensor is not None:
            soc_max = capacity_sensor.generic_asset.get_attribute("max_soc_in_mwh")
        if soc_max is None:
            raise ValueError(
                "Cannot derive state of charge from a `state-of-charge` sensor with '%' unit without `soc-max`."
            )
        if isinstance(soc_max, (Sensor, SensorReference)):
            raise ValueError(
                "Cannot derive state of charge from a `state-of-charge` sensor with '%' unit when `soc-max` is a sensor reference."
            )
        if isinstance(soc_max, (int, float)):
            return str(ur.Quantity(soc_max, soc_unit).to("MWh"))
        return str(ur.Quantity(soc_max).to("MWh"))

    def _convert_soc_value_to_mwh(
        self,
        value: float,
        from_unit: str,
        flex_model: dict,
        sensor: Sensor | None = None,
    ) -> float:
        capacity = (
            self._get_soc_capacity_for_percent_conversion(flex_model, sensor)
            if from_unit == "%"
            else None
        )
        return convert_units(
            data=value,
            from_unit=from_unit,
            to_unit="MWh",
            capacity=capacity,
        )

    def _resolve_soc_at_start_from_sensor(
        self,
        state_of_charge_sensor: Sensor | SensorReference,
        flex_model: dict,
        sensor: Sensor | None = None,
    ) -> float:
        """Resolve ``soc-at-start`` from a ``state-of-charge`` sensor.

        :param state_of_charge_sensor: Instantaneous SoC sensor or sensor reference (with optional source filters).
        :param flex_model:             Flex model containing the SoC configuration.
        :param sensor:                 Optional scheduled power sensor.
        :returns:                      Starting SoC in MWh.
        """
        # Unpack SensorReference to extract the underlying sensor and any source filters.
        if isinstance(state_of_charge_sensor, SensorReference):
            source_types = state_of_charge_sensor.source_types
            exclude_source_types = state_of_charge_sensor.exclude_source_types
            sources = state_of_charge_sensor.sources
            source_account_ids = (
                [a.id for a in state_of_charge_sensor.source_account]
                if state_of_charge_sensor.source_account
                else None
            )
            soc_sensor = state_of_charge_sensor.sensor
        else:
            source_types = None
            exclude_source_types = None
            sources = None
            source_account_ids = None
            soc_sensor = state_of_charge_sensor

        lookup_radius = self._get_soc_lookup_radius(sensor)
        nearest_belief = nearest_soc_belief(
            soc_sensor,
            self.start,
            lookup_radius,
            source_types=source_types,
            exclude_source_types=exclude_source_types,
            source=sources,
            source_account_ids=source_account_ids,
        )
        if nearest_belief is None:
            raise ValueError(
                f"No recent state-of-charge value found for sensor {soc_sensor.id} "
                f"within {lookup_radius} of schedule start {self.start.isoformat()}."
            )

        value = nearest_belief["event_value"]
        if isinstance(state_of_charge_sensor, SensorReference):
            value = state_of_charge_sensor.apply_bounds(np.array([value]))[0]
        self._record_soc_at_start_datetime(soc_sensor.id, nearest_belief["event_start"])

        return self._convert_soc_value_to_mwh(
            value=value,
            from_unit=soc_sensor.unit,
            flex_model=flex_model,
            sensor=sensor,
        )

    def _resolve_soc_at_start_from_time_series(
        self, soc_time_series: list[dict], sensor: Sensor | None = None, stock_key=None
    ) -> float:
        """Resolve ``soc-at-start`` from a ``state-of-charge`` time series.

        :param soc_time_series: SoC time series specification.
        :param sensor:          Optional scheduled power sensor.
        :param stock_key:       Key of the stock whose SoC is being resolved, if known
                                (a time series does not resolve to a stock key by itself).
        :returns:               Starting SoC in MWh.
        """
        lookup_radius = self._get_soc_lookup_radius(sensor)
        normalized_segments = [
            {
                "start": pd.Timestamp(segment["start"]),
                "end": pd.Timestamp(segment["end"]),
                "value": ur.Quantity(segment["value"]).to("MWh"),
            }
            for segment in soc_time_series
        ]
        matching_segments = [
            segment
            for segment in normalized_segments
            if segment["start"] <= self.start < segment["end"]
        ]
        if matching_segments:
            latest_matching_segment = max(
                matching_segments, key=lambda segment: segment["start"]
            )
            return (latest_matching_segment["value"] / ur.Quantity("MWh")).magnitude

        candidate_segments = []
        for segment in normalized_segments:
            start_distance = abs(segment["start"] - self.start)
            end_distance = abs(segment["end"] - self.start)
            distance = min(start_distance, end_distance)
            if distance <= lookup_radius:
                candidate_segments.append((distance, segment))

        if not candidate_segments:
            raise ValueError(
                f"No recent state-of-charge value found in the provided `state-of-charge` time series "
                f"within {lookup_radius} of schedule start {self.start.isoformat()}."
            )

        _, nearest_segment = min(candidate_segments, key=lambda item: item[0])
        self._record_soc_at_start_datetime(stock_key, nearest_segment["start"])
        return (nearest_segment["value"] / ur.Quantity("MWh")).magnitude

    def _resolve_soc_at_start_from_state_of_charge(
        self, flex_model: dict, sensor: Sensor | None = None
    ) -> float | None:
        """Resolve ``soc-at-start`` from the ``state-of-charge`` field.

        :param flex_model: Flex model containing the SoC configuration.
        :param sensor:     Optional scheduled power sensor.
        :returns:          Starting SoC in MWh if it can be inferred.
        """
        state_of_charge = flex_model.get("state-of-charge")
        if isinstance(state_of_charge, SensorReference):
            return self._resolve_soc_at_start_from_sensor(
                state_of_charge, flex_model, sensor
            )
        if isinstance(state_of_charge, Sensor):
            return self._resolve_soc_at_start_from_sensor(
                state_of_charge, flex_model, sensor
            )
        if isinstance(state_of_charge, list):
            return self._resolve_soc_at_start_from_time_series(state_of_charge, sensor)
        if isinstance(state_of_charge, dict) and "sensor" in state_of_charge:
            sensor_id = (
                state_of_charge["sensor"].id
                if isinstance(state_of_charge["sensor"], Sensor)
                else state_of_charge["sensor"]
            )
            state_of_charge_sensor = db.session.get(Sensor, sensor_id)
            if state_of_charge_sensor is None:
                raise ValueError(
                    f"State-of-charge sensor with id {sensor_id} was not found."
                )
            source_filter_keys = {
                "source-types",
                "exclude-source-types",
                "sources",
                "source-account",
            }
            if not source_filter_keys.isdisjoint(state_of_charge.keys()):
                state_of_charge_sensor = VariableQuantityField(
                    to_unit="MWh",
                    return_magnitude=False,
                    additional_sensor_units=["%"],
                ).deserialize({**state_of_charge, "sensor": sensor_id})
            return self._resolve_soc_at_start_from_sensor(
                state_of_charge_sensor, flex_model, sensor
            )
        return None

    def _resolve_stock_soc_at_start(
        self, stock_model: dict, sensor: Sensor | None = None, stock_key=None
    ) -> float | None:
        """Resolve or default a stock's soc-at-start (in MWh).

        Used in multi-device mode, where soc-at-start is not resolved during deserialization.
        This mirrors ``ensure_soc_at_start()`` for the deserialized stock-owning entry:
        resolve a configured ``state_of_charge``, fall back to the legacy asset attribute,
        and finally default constrained storage to an empty stock.

        In line with single-sensor mode's ``ensure_soc_at_start()``,
        a state of charge that is given but cannot be resolved fails the schedule:
        a ``ValueError`` is raised, e.g. for a state-of-charge sensor without a recent value.

        :param stock_model: The deserialized flex-model entry owning the stock's SoC parameters.
        :param sensor:      The stock's (first) device power sensor, used for the SoC lookup radius.
        :returns:           Starting stock in MWh, or None if the entry has no state-of-charge semantics.
        """
        state_of_charge = stock_model.get("state_of_charge")
        if isinstance(state_of_charge, (Sensor, SensorReference)):
            # The percent-conversion helpers expect a pre-deserialization (hyphenated) flex model,
            # while the stock-owning entry is already deserialized (underscored keys, values in MWh).
            percent_conversion_model = {
                "soc-max": stock_model.get("soc_max"),
                "soc-unit": "MWh",
            }
            return self._resolve_soc_at_start_from_sensor(
                state_of_charge, percent_conversion_model, sensor
            )
        if isinstance(state_of_charge, list):
            return self._resolve_soc_at_start_from_time_series(
                state_of_charge, sensor, stock_key=stock_key
            )

        # Keep the historical empty-stock fallback when absolute SoC matters.
        if _has_absolute_soc_constraints(stock_model):
            return 0
        return None

    def possibly_extend_end(self, soc_targets, sensor: Sensor = None):
        """Extend schedule period in case a target exceeds its end.

        The schedule's duration is possibly limited by the server config setting 'FLEXMEASURES_MAX_PLANNING_HORIZON'.

        todo: when deserialize_flex_config becomes a single schema for the whole scheduler,
              this function would become a class method with a @post_load decorator.
        """
        if sensor is None:
            sensor = self.sensor
            # todo: what if self.sensor is None, too

        if soc_targets and not isinstance(soc_targets, (Sensor, SensorReference)):
            max_target_datetime = max([soc_target["end"] for soc_target in soc_targets])
            # Off-tick target times are preserved during deserialization, and their
            # projection moves the target to the next scheduling tick. Ceil to the
            # scheduling resolution, so the projected target still falls within the
            # schedule (instead of being disregarded as beyond its end).
            resolution = self.resolution or to_scheduling_resolution(
                sensor.event_resolution
            )
            if resolution not in (None, timedelta(0)):
                max_target_datetime = ceil_to_resolution(
                    pd.Timestamp(max_target_datetime), resolution
                ).to_pydatetime()
            if max_target_datetime > self.end:
                max_server_horizon = get_max_planning_horizon(sensor.event_resolution)
                if max_server_horizon:
                    self.end = min(max_target_datetime, self.start + max_server_horizon)
                else:
                    self.end = max_target_datetime

    def ensure_soc_at_start(
        self, flex_model: dict | None = None, sensor: Sensor | None = None
    ) -> dict:
        """
        Ensure we have a starting state of charge - if needed.
        Preferably, a starting soc is given.
        Otherwise, we try to retrieve the current state of charge from the configured ``state-of-charge`` field.
        If that doesn't work, we try the (old-style) asset attribute.
        Finally, we default the starting soc to 0 when there are soc constraints.
        Some assets don't use the concept of a state of charge,
        and without soc targets or bounds the starting soc doesn't matter.
        """
        if flex_model is None:
            flex_model = self.flex_model
        if sensor is None:
            sensor = self.sensor

        if not self.has_soc_at_start_in(flex_model) and "state-of-charge" in flex_model:
            try:
                flex_model["soc-at-start"] = (
                    str(
                        self._resolve_soc_at_start_from_state_of_charge(
                            flex_model, sensor
                        )
                    )
                    + "MWh"
                )
            except ValueError:
                # A device pinned at zero power throughout the schedule cannot change its stock, such as a charger without a car,
                # so its starting stock does not matter: it gets no stock constraints, as a device without a state of charge.
                if not self._is_pinned_idle_in_raw(flex_model, sensor):
                    raise
                current_app.logger.info(
                    f"No recent state of charge for sensor {sensor.id if sensor else None}, "
                    "but the device is pinned at zero power throughout the schedule: "
                    "scheduling it without stock constraints."
                )
                for field in _SOC_CONSTRAINT_FIELDS:
                    flex_model.pop(field, None)
                return flex_model

        if not self.has_soc_at_start_in(flex_model) and _has_absolute_soc_constraints(
            flex_model
        ):
            flex_model["soc-at-start"] = 0

        return flex_model

    def get_min_max_targets(self) -> tuple[float | None, float | None]:
        """This happens before deserializing the flex-model."""
        min_target = None
        max_target = None

        # if the SOC targets are defined as a Sensor, we don't get min max values
        if isinstance(self.flex_model.get("soc-targets"), dict):
            return None, None

        if "soc-targets" in self.flex_model and len(self.flex_model["soc-targets"]) > 0:
            min_target = min(
                [target["value"] for target in self.flex_model["soc-targets"]]
            )
            max_target = max(
                [target["value"] for target in self.flex_model["soc-targets"]]
            )
        return min_target, max_target

    def _get_device_power_capacity(
        self,
        flex_model: list[dict],
        assets: list[Asset],
        query_window: tuple[datetime, datetime],
        resolution: timedelta,
        beliefs_before: datetime | None,
    ) -> list[Sensor | SensorReference | list[dict] | ur.Quantity | pd.Series]:
        """The device power capacity for each device must be known for the optimization problem to stay bounded.

        We search for the power capacity in the following order:
        1. Look for the power_capacity_in_mw field in the deserialized flex-model.
        2. Look for the power-capacity flex-model field of the asset.
        3. Look for the greatest device consumption-capacity or production-capacity.
        4. Look for the site-power-capacity attribute of the asset.
        """
        power_capacities = []
        for flex_model_d, asset in zip(flex_model, assets):

            # 1 and 2
            power_capacity_in_mw = flex_model_d.get(
                "power_capacity_in_mw",
                asset.flex_model.get("power-capacity"),
            )
            if power_capacity_in_mw is not None:
                power_capacities.append(
                    self._ensure_variable_quantity(power_capacity_in_mw, "MW")
                )
                continue

            # 3
            fallback_capacity = self._get_largest_device_capacity(
                flex_model_d=flex_model_d,
                query_window=query_window,
                resolution=resolution,
                beliefs_before=beliefs_before,
            )
            if fallback_capacity is not None:
                current_app.logger.warning(
                    f"Missing 'power-capacity' on asset {asset.id}. "
                    "Using the largest configured directional capacity instead."
                )
                power_capacities.append(fallback_capacity)
                continue

            # 4
            site_power_capacity = asset.get_attribute("site-power-capacity")
            if site_power_capacity is not None:
                current_app.logger.warning(
                    f"Missing 'power-capacity' on asset {asset.id}. Using site-power-capacity instead."
                )
                if isinstance(site_power_capacity, dict):
                    site_power_capacity = site_power_capacity.get("sensor", None)
                    if site_power_capacity is None:
                        raise ValueError(
                            f"site-power-capacity attribute on asset {asset.id} is a dict, but has no sensor key."
                        )

                power_capacities.append(
                    self._ensure_variable_quantity(site_power_capacity, "MW")
                )
                continue

            raise ValueError(
                f"Power capacity on asset {asset.id} is not defined in the flex-model."
            )
        return power_capacities

    @staticmethod
    def _is_pinned_idle(
        flex_model_d: dict,
        query_window: tuple[datetime, datetime],
        resolution: timedelta,
        belief_time: datetime | None = None,
    ) -> bool:
        """Return whether a device's power is pinned at zero throughout the schedule.

        That is, its power capacity is given and zero over the whole window,
        or its consumption capacity and its production capacity are both given, and zero over the whole window.
        A capacity that is missing, unknown somewhere, or above zero anywhere leaves the device able to move power.

        :param flex_model_d: The device's deserialized flex-model entry.
        :param query_window: The schedule's start and end.
        :param resolution:   The schedule's resolution.
        :param belief_time:  The schedule's belief time, for capacities given as sensors.
        """

        def is_zero_throughout(capacity) -> bool:
            if capacity is None:
                return False
            series = get_continuous_series_sensor_or_quantity(
                variable_quantity=capacity,
                unit="MW",
                query_window=query_window,
                resolution=resolution,
                beliefs_before=belief_time,
            )
            return not (
                series.empty or series.isna().any() or (series.abs() > 1e-9).any()
            )

        if is_zero_throughout(flex_model_d.get("power_capacity_in_mw")):
            return True
        return all(
            is_zero_throughout(flex_model_d.get(field))
            for field in ("consumption_capacity", "production_capacity")
        )

    def _is_pinned_idle_in_raw(
        self, flex_model: dict, sensor: Sensor | None = None
    ) -> bool:
        """Return whether a device's power is pinned at zero throughout the schedule, for a flex-model not yet deserialized (see :meth:`_is_pinned_idle`)."""
        if sensor is None:
            sensor = self.sensor
        schema = StorageFlexModelSchema(start=self.start, sensor=sensor)
        deserialized = {}
        for field, data_key in (
            ("power_capacity_in_mw", "power-capacity"),
            ("consumption_capacity", "consumption-capacity"),
            ("production_capacity", "production-capacity"),
        ):
            if flex_model.get(data_key) is not None:
                deserialized[field] = schema.fields[field].deserialize(
                    flex_model[data_key], data_key, flex_model
                )
        resolution = self.resolution or (
            to_scheduling_resolution(sensor.event_resolution) if sensor else None
        )
        return self._is_pinned_idle(
            deserialized, (self.start, self.end), resolution, self.belief_time
        )

    @staticmethod
    def _default_missing_directional_capacity_to_zero(flex_model_d: dict) -> None:
        """Given a missing capacity opposite a non-zero directional capacity, default the missing capacity to zero."""
        consumption_capacity = flex_model_d.get("consumption_capacity")
        production_capacity = flex_model_d.get("production_capacity")
        has_consumption_capacity = consumption_capacity is not None
        has_production_capacity = production_capacity is not None

        if (
            has_consumption_capacity
            and not has_production_capacity
            and MetaStorageScheduler._is_non_zero_capacity(consumption_capacity)
        ):
            flex_model_d["production_capacity"] = ur.Quantity("0 MW")
        elif (
            has_production_capacity
            and not has_consumption_capacity
            and MetaStorageScheduler._is_non_zero_capacity(production_capacity)
        ):
            flex_model_d["consumption_capacity"] = ur.Quantity("0 MW")

    @staticmethod
    def _is_non_zero_capacity(
        capacity: str | int | float | ur.Quantity | Sensor | SensorReference | list,
    ) -> bool:
        """Return whether a configured capacity should imply zero capacity in the opposite direction."""
        if isinstance(capacity, (Sensor, SensorReference)):
            return True
        if isinstance(capacity, list):
            return any(
                MetaStorageScheduler._is_non_zero_capacity(event["value"])
                for event in capacity
            )
        if isinstance(capacity, str):
            capacity = ur.Quantity(capacity)
        if isinstance(capacity, ur.Quantity):
            return bool(np.any(capacity.magnitude != 0))
        return capacity != 0

    def _get_largest_device_capacity(
        self,
        flex_model_d: dict,
        query_window: tuple[datetime, datetime],
        resolution: timedelta,
        beliefs_before: datetime | None,
    ) -> Sensor | SensorReference | list[dict] | ur.Quantity | pd.Series | None:
        """Return the largest configured directional capacity, if any."""
        capacity_fields = ("consumption_capacity", "production_capacity")
        configured_capacity_fields = [
            field for field in capacity_fields if flex_model_d.get(field) is not None
        ]
        if not configured_capacity_fields:
            return None
        capacities = [
            self._ensure_variable_quantity(flex_model_d[field], "MW")
            for field in configured_capacity_fields
        ]

        capacity_series = [
            get_continuous_series_sensor_or_quantity(
                variable_quantity=capacity,
                unit="MW",
                query_window=query_window,
                resolution=resolution,
                beliefs_before=beliefs_before,
                min_value=0,
                # Normally, we'd resolve overlapping time series segments for capacities with "min", but here our goal is to find the maximum capacity.
                resolve_overlaps="max",
            )
            for capacity in capacities
        ]
        largest_capacity = pd.concat(capacity_series, axis=1).max(axis=1)
        if largest_capacity.isna().all():
            return None
        if (
            len(configured_capacity_fields) == 1
            and largest_capacity.fillna(0).eq(0).all()
        ):
            return None
        return largest_capacity

    def _ensure_variable_quantity(
        self, value: str | int | float | ur.Quantity | pd.Series, unit: str
    ) -> Sensor | SensorReference | list[dict] | ur.Quantity | pd.Series:
        if isinstance(value, str):
            q = ur.Quantity(value).to(unit)
        elif isinstance(value, (float, int)):
            q = ur.Quantity(f"{value} {unit}")
        elif isinstance(value, (Sensor, SensorReference, list, ur.Quantity, pd.Series)):
            q = value
        else:
            raise TypeError(
                f"Unsupported type '{type(value)}' to describe Quantity. Value: {value}"
            )
        return q


class StorageScheduler(MetaStorageScheduler):
    __version__ = "11"
    __author__ = "Seita"

    @staticmethod
    def _apply_stock_delta_slack(
        device_constraints: list[pd.DataFrame],
        model,
        sensors: list,
        resolution: timedelta,
        currency_unit: str,
    ) -> list[pd.DataFrame]:
        """Take the part of each device's stock delta that the plan leaves unapplied out of its stock delta.

        The state-of-charge schedule is then built from the stock delta the plan actually applies,
        so it shows the stock the plan expects, rather than a stock that crosses ``soc-min`` or ``soc-max``.
        The device constraints are copied where they change, so the originals are left as they were.
        A warning states how much forecast usage and gain the plan left out, per device, and at what price.
        It states what was left out, not why:
        usually, the forecast outruns what the device can deliver,
        but a ``soc-delta-breach-price`` set below the energy prices also makes leaving the forecast out the cheaper option.
        """
        slack_devices = list(getattr(model, "sd", []))
        if not slack_devices:
            return device_constraints
        device_constraints = list(device_constraints)
        for d in slack_devices:
            slack = pd.Series(
                [model.stock_delta_slack[d, j].value or 0 for j in model.j],
                index=device_constraints[d].index,
            )
            # The slack is in MW per time step, like the stock delta, so its energy is the slack times the resolution.
            energy = slack * (resolution / timedelta(hours=1))
            usage_left_out = float(energy[energy > 0].sum())
            # abs() rather than a minus sign, so that no gain left out reads as 0, not -0
            gain_left_out = abs(float(energy[energy < 0].sum()))
            if usage_left_out <= 0 and gain_left_out <= 0:
                continue
            # The price at which the plan left the most out (the price the solver sees is discounted slightly over time, as a tie-break).
            price = device_constraints[d]["stock delta breach price"][
                slack.abs().idxmax()
            ]
            device_constraints[d] = device_constraints[d].copy()
            device_constraints[d]["stock delta"] = (
                device_constraints[d]["stock delta"] + slack
            )
            device = sensors[d] if d < len(sensors) and sensors[d] is not None else d
            current_app.logger.warning(
                f"The schedule for device {device} leaves {usage_left_out:.6g} MWh of forecast soc-usage unserved and {gain_left_out:.6g} MWh of forecast soc-gain unabsorbed,"
                f" at a soc-delta-breach-price of {price:.6g} {currency_unit}/MWh."
                " The state-of-charge schedule reflects this."
            )
        return device_constraints

    @staticmethod
    def _apply_planned_mode_efficiencies(
        device_constraints: list[pd.DataFrame], model
    ) -> list[pd.DataFrame]:
        """Set each device's conversion efficiencies to those of the operation mode the plan runs it in, at every time step.

        Only devices with an operation mode that states an efficiency of its own are affected.
        The state-of-charge schedule is then built from the efficiencies the plan converts at, so it shows the stock the plan expects.
        The mode comes from the solver rather than from the planned power, as modes with overlapping power ranges may convert differently.
        The device constraints are copied where they change, so the originals are left as they were.
        """
        device_constraints = list(device_constraints)
        for d, constraints in enumerate(device_constraints):
            bands = StorageScheduler._bands_with_own_efficiency(constraints)
            if not bands:
                continue
            planned = [
                max(range(len(bands)), key=lambda b: model.device_band[d, b, j].value)
                for j in model.j
            ]
            constraints = constraints.copy()
            constraints["derivative up efficiency"] = [
                bands[b].up_efficiency[j] for j, b in enumerate(planned)
            ]
            constraints["derivative down efficiency"] = [
                bands[b].down_efficiency[j] for j, b in enumerate(planned)
            ]
            device_constraints[d] = constraints
        return device_constraints

    @staticmethod
    def _build_soc_schedule(  # noqa: C901
        flex_model: list[dict],
        ems_schedule: list[pd.Series],
        soc_at_start: list[float],
        device_constraints: list,
        resolution: timedelta,
        stock_groups: dict[int, list[int]],
    ) -> tuple[dict, dict]:
        """Build the state-of-charge schedule for each stock group.

        Supports both:
        - original logic: one device per stock group
        - local/shared-stock logic: multiple devices contribute to one shared stock

        For shared stock groups, each device contribution is integrated separately with its own conversion efficiencies and stock delta,
        then summed.
        The shared initial stock is integrated along with the first device's contribution,
        so that the storage losses apply to it, too.
        All contributions use the group's storage efficiency, taken from its first device,
        just like the solver does (see ``group_stock_balance``).

        Also computes the MWh SoC for devices that have ``soc-minima`` or ``soc-maxima`` constraints
        (even without a state-of-charge sensor) so that unresolved targets can be checked later.
        For a shared stock group, every device in the group is tracked against the group's
        combined MWh SoC series, since they share the same physical stock.

        Converts the integrated stock schedule from MWh to the state-of-charge sensor unit.
        For '%' sensors, the soc-max flex-model field is used as capacity.
        If soc-max is missing or zero for a '%' sensor, the schedule is skipped with a warning.

        Note: soc-max is a QuantityField (not a VariableQuantityField), so it is always a float
        after deserialization and cannot be a sensor reference.
        The isinstance guard below is therefore a defensive check for forward-compatibility.

        :returns: Tuple of (soc_schedule keyed by SoC sensor in sensor unit,
                            soc_schedule_mwh keyed by device index in MWh).
        """
        soc_schedule = {}
        soc_schedule_mwh = {}

        for stock_id, devices in stock_groups.items():
            if not devices:
                continue

            d0 = devices[0]
            flex_model_d0 = flex_model[d0]

            state_of_charge_sensor = flex_model_d0.get("state_of_charge")
            if isinstance(state_of_charge_sensor, SensorReference):
                state_of_charge_sensor = state_of_charge_sensor.sensor
            has_soc_sensor = isinstance(state_of_charge_sensor, Sensor)
            has_soc_minima_maxima = any(
                flex_model[d].get("soc_minima") is not None
                or flex_model[d].get("soc_maxima") is not None
                for d in devices
            )
            # Skip stock groups that neither have a SoC sensor nor soc-minima/soc-maxima constraints
            if not has_soc_sensor and not has_soc_minima_maxima:
                continue
            # Skip stock groups without a known initial SoC (required for integration)
            if soc_at_start[d0] is None:
                continue

            # Build the SoC series (in MWh) for this stock group
            if len(devices) > 1:
                soc_contributions = []
                reference_index = None
                # The storage losses apply to the shared stock as a whole, including its initial stock.
                # Integration being linear in the initial stock and the stock changes,
                # integrating the initial stock along with one contribution only,
                # and using one storage efficiency for all contributions,
                # gives the same stock as the solver's recursion over the group.
                storage_efficiency = (
                    device_constraints[d0]["efficiency"].astype(float).fillna(1)
                )

                for d in devices:
                    contribution = integrate_time_series(
                        series=ems_schedule[d],
                        initial_stock=soc_at_start[d0] if d == d0 else 0,
                        stock_delta=device_constraints[d]["stock delta"]
                        * resolution
                        / timedelta(hours=1),
                        up_efficiency=device_constraints[d]["derivative up efficiency"],
                        down_efficiency=device_constraints[d][
                            "derivative down efficiency"
                        ],
                        storage_efficiency=storage_efficiency,
                    )
                    soc_contributions.append(contribution)

                    if reference_index is None:
                        reference_index = contribution.index

                soc_mwh = pd.Series(
                    [
                        sum(contrib.iloc[i] for contrib in soc_contributions)
                        for i in range(len(soc_contributions[0]))
                    ],
                    index=reference_index,
                )
            else:
                soc_mwh = integrate_time_series(
                    series=ems_schedule[d0],
                    initial_stock=soc_at_start[d0],
                    stock_delta=device_constraints[d0]["stock delta"]
                    * resolution
                    / timedelta(hours=1),
                    up_efficiency=device_constraints[d0]["derivative up efficiency"],
                    down_efficiency=device_constraints[d0][
                        "derivative down efficiency"
                    ],
                    storage_efficiency=device_constraints[d0]["efficiency"]
                    .astype(float)
                    .fillna(1),
                )

            # Record the MWh SoC for each device in this stock group, keyed by device
            # index, so unresolved soc-minima/soc-maxima targets can be checked later.
            for d in devices:
                if soc_at_start[d] is not None:
                    soc_schedule_mwh[d] = soc_mwh

            # Convert to the shared SoC sensor's unit, if this group has one
            if has_soc_sensor:
                soc_unit = state_of_charge_sensor.unit
                capacity = None
                if soc_unit == "%":
                    soc_max = flex_model_d0.get("soc_max")
                    if isinstance(soc_max, (Sensor, SensorReference)):
                        raise ValueError(
                            f"Cannot convert state-of-charge schedule to '%' unit for sensor "
                            f"{state_of_charge_sensor.id}: soc-max as a sensor reference is "
                            "not supported for '%' unit conversion."
                        )
                    if not soc_max:
                        raise ValueError(
                            f"Cannot convert state-of-charge schedule to '%' unit for sensor "
                            f"{state_of_charge_sensor.id}: soc-max is missing or zero."
                        )
                    capacity = (
                        f"{soc_max} MWh"  # all flex model fields are in MWh by now
                    )

                soc_schedule[state_of_charge_sensor] = convert_units(
                    soc_mwh,
                    from_unit="MWh",
                    to_unit=soc_unit,
                    capacity=capacity,
                )

        return soc_schedule, soc_schedule_mwh

    def _soc_target_violations(
        self,
        soc_targets,
        soc_mwh: pd.Series,
        start: datetime,
        end: datetime,
        resolution: timedelta,
        precision: int,
        most_relevant_only: bool,
    ) -> list[dict]:
        """Report time slots where the scheduled state of charge misses a soc target.

        A target is a two-sided constraint, so a violation is the absolute deviation from
        the target, in either direction. There is no headroom to report when a target is
        met, so targets never produce a "resolved" entry.
        """
        if soc_targets is None:
            return []
        soc_targets_series = get_continuous_series_sensor_or_quantity(
            variable_quantity=soc_targets,
            unit="MWh",
            query_window=(start + resolution, end + resolution),
            resolution=resolution,
            beliefs_before=self.belief_time,
            as_instantaneous_events=True,
            resolve_overlaps="first",
        )
        defined_targets = soc_targets_series.dropna()
        if len(defined_targets) == 0:
            return []
        deviations = (soc_mwh.reindex(defined_targets.index) - defined_targets).abs()
        # Ignore deviations that would round away at the reporting precision.
        violations = deviations[deviations.mul(1000).round(precision) > 0]
        if violations.empty:
            return []
        violation_times = (
            [violations.index[0]] if most_relevant_only else violations.index
        )
        return [
            {
                "datetime": t.tz_convert("UTC").isoformat(),
                "violation": f"{round(float(violations[t]) * 1000, precision)} kWh",
            }
            for t in violation_times
        ]

    def _compute_unresolved_targets(
        self,
        flex_model: list[dict],
        soc_schedule_mwh: dict,
        start: datetime,
        end: datetime,
        resolution: timedelta,
        most_relevant_only: bool = False,
    ) -> tuple[list, list]:
        """Compute unmet and met SoC minima/maxima targets per device.

        For each device that has ``soc-minima`` or ``soc-maxima`` constraints in the flex model,
        compares the computed MWh SoC schedule against those constraints.
        Devices without a ``state_of_charge`` Sensor are included
        as long as a device key can be determined from the power sensor.

        The result includes asset ID for each constraint.
        Devices for which an asset ID cannot be determined are skipped.

        Constraints are evaluated over the window ``(start + resolution, end)``
        (i.e. the first scheduled slot through the end of the schedule).
        The ``start`` slot itself is the initial condition (``soc_at_start``),
        not a scheduled value, so it is excluded.

        Note: ``soc-targets`` are modelled as hard constraints and are not checked here,
        as by definition the scheduler will not allow any deviation from them.

        :param flex_model:        The deserialized flex model (list of per-device dicts).
        :param soc_schedule_mwh:  MWh SoC schedule keyed by device index ``d``.
        :param start:             Start of the schedule.
        :param end:               End of the schedule.
        :param resolution:        Schedule resolution.
        :param most_relevant_only: If False (the default), report every violated/met slot.
                                    If True, report only the single most relevant slot
                                    (the first violation, or the tightest margin).
                                    Either way, the result holds a list.
        :returns: A tuple ``(unresolved, resolved)``.

                  ``unresolved`` is a list of dicts, each with ``"asset"`` field and constraint info.
                  Each constraint entry is a list of dicts
                  ``{"datetime": <ISO 8601 UTC string>, "violation": "<value> kWh"}``
                  (one per violated slot, or just the first if ``most_relevant_only`` is True),
                  where ``violation`` is always positive.

                  ``resolved`` is also a list of dicts with ``"asset"`` field and constraint info.
                  Each constraint entry is a list of dicts
                  ``{"datetime": <ISO 8601 UTC string>, "margin": "<value> kWh"}``
                  (one per met slot, or just the slot with the tightest/smallest positive
                  margin if ``most_relevant_only`` is True).
        """
        # Use the configured rounding precision, or the scheduler's default of 6.
        precision = self.round_to_decimals if self.round_to_decimals is not None else 6

        unresolved: list = []
        resolved: list = []

        for d, flex_model_d in enumerate(flex_model):
            soc_mwh = soc_schedule_mwh.get(d)
            if soc_mwh is None:
                continue

            # Determine device key: prefer asset ID, fall back to power sensor ID.
            # Devices without a state-of-charge sensor are included as long as a
            # key can be derived from the power sensor's generic asset (or the
            # power sensor itself).
            # In single-sensor mode the flex_model entry has no "sensor" key;
            # fall back to self.sensor (set when the scheduler was given a Sensor).
            power_sensor = flex_model_d.get("sensor") or self.sensor
            if (
                power_sensor is not None
                and hasattr(power_sensor, "generic_asset")
                and power_sensor.generic_asset is not None
            ):
                asset_id = power_sensor.generic_asset.id
            else:
                continue

            device_violations: dict = {}
            device_resolved: dict = {}

            # Check soc_minima (first time slot where scheduled SoC < minima)
            soc_minima_d = flex_model_d.get("soc_minima")
            if soc_minima_d is not None:
                soc_minima_series = get_continuous_series_sensor_or_quantity(
                    variable_quantity=soc_minima_d,
                    unit="MWh",
                    query_window=(start + resolution, end + resolution),
                    resolution=resolution,
                    beliefs_before=self.belief_time,
                    as_instantaneous_events=True,
                    resolve_overlaps="max",
                )
                defined_minima = soc_minima_series.dropna()
                if len(defined_minima) > 0:
                    aligned_soc = soc_mwh.reindex(defined_minima.index)
                    shortages = defined_minima - aligned_soc
                    violations = shortages[shortages > 0]
                    if not violations.empty:
                        violation_times = (
                            [violations.index[0]]
                            if most_relevant_only
                            else violations.index
                        )
                        device_violations["soc-minima"] = [
                            {
                                "datetime": t.tz_convert("UTC").isoformat(),
                                "violation": f"{round(float(violations[t]) * 1000, precision)} kWh",
                            }
                            for t in violation_times
                        ]
                    else:
                        # All minima met — margins are the headroom above the minimum.
                        # violations.empty guarantees shortages <= 0, so margins (soc - minima) >= 0.
                        margins = aligned_soc - defined_minima
                        margin_times = (
                            [margins.idxmin()] if most_relevant_only else margins.index
                        )
                        device_resolved["soc-minima"] = [
                            {
                                "datetime": t.tz_convert("UTC").isoformat(),
                                "margin": f"{round(float(margins[t]) * 1000, precision)} kWh",
                            }
                            for t in margin_times
                        ]

            # Check soc_maxima (first time slot where scheduled SoC > maxima)
            soc_maxima_d = flex_model_d.get("soc_maxima")
            if soc_maxima_d is not None:
                soc_maxima_series = get_continuous_series_sensor_or_quantity(
                    variable_quantity=soc_maxima_d,
                    unit="MWh",
                    query_window=(start + resolution, end + resolution),
                    resolution=resolution,
                    beliefs_before=self.belief_time,
                    as_instantaneous_events=True,
                    resolve_overlaps="min",
                )
                defined_maxima = soc_maxima_series.dropna()
                if len(defined_maxima) > 0:
                    aligned_soc = soc_mwh.reindex(defined_maxima.index)
                    excesses = aligned_soc - defined_maxima
                    violations = excesses[excesses > 0]
                    if not violations.empty:
                        violation_times = (
                            [violations.index[0]]
                            if most_relevant_only
                            else violations.index
                        )
                        device_violations["soc-maxima"] = [
                            {
                                "datetime": t.tz_convert("UTC").isoformat(),
                                "violation": f"{round(float(violations[t]) * 1000, precision)} kWh",
                            }
                            for t in violation_times
                        ]
                    else:
                        # All maxima met — margins are the headroom below the maximum.
                        # violations.empty guarantees excesses <= 0, so margins (maxima - soc) >= 0.
                        margins = defined_maxima - aligned_soc
                        margin_times = (
                            [margins.idxmin()] if most_relevant_only else margins.index
                        )
                        device_resolved["soc-maxima"] = [
                            {
                                "datetime": t.tz_convert("UTC").isoformat(),
                                "margin": f"{round(float(margins[t]) * 1000, precision)} kWh",
                            }
                            for t in margin_times
                        ]

            target_violations = self._soc_target_violations(
                soc_targets=flex_model_d.get("soc_targets"),
                soc_mwh=soc_mwh,
                start=start,
                end=end,
                resolution=resolution,
                precision=precision,
                most_relevant_only=most_relevant_only,
            )
            if target_violations:
                device_violations["soc-targets"] = target_violations

            if device_violations:
                violation_entry = {"asset": asset_id}
                violation_entry.update(device_violations)
                unresolved.append(violation_entry)
            if device_resolved:
                resolved_entry = {"asset": asset_id}
                resolved_entry.update(device_resolved)
                resolved.append(resolved_entry)

        return unresolved, resolved

    @staticmethod
    def _build_consumption_production_schedules(
        flex_model: list[dict],
        ems_schedule: pd.DataFrame,
    ) -> dict:
        """Build consumption and/or production power schedules for devices that define output sensors.

        Each device's flex model may define a ``consumption`` sensor, a ``production`` sensor, or both.
        The schedule stored on each sensor depends on which sensors are defined:

        - **Only** ``consumption`` **sensor defined**: the full power schedule is written to that
          sensor using the scheduler's native sign convention (consumption positive, production
          negative). ``make_schedule`` applies no further sign change because the sensor already
          has ``consumption_is_positive=True``.
        - **Only** ``production`` **sensor defined**: the full power schedule is written to that
          sensor in the scheduler's native sign convention (consumption positive, production
          negative). ``make_schedule`` inverts the sign based on the sensor's
          ``consumption_is_positive=False`` attribute so that production is stored as positive values.
        - **Both** ``consumption`` **and** ``production`` **sensors defined**: only the non-negative
          part of the schedule (charging / consuming) is written to the consumption sensor, and only
          the non-positive part (discharging / producing, still as negative values) is written to
          the production sensor. ``make_schedule`` inverts the sign for the production sensor.

        The ``consumption_is_positive`` attribute is set on each output sensor when the scheduling
        job is created (see ``create_scheduling_job``), not here. This method only clips the
        series; sign handling is left entirely to ``make_schedule``.

        Unit conversion from MW to each sensor's unit is applied.

        :param flex_model:    List of per-device flex models (after deserialization).
        :param ems_schedule:  DataFrame of per-device power schedules in MW (consumption positive).
        :returns:             Dict mapping each output sensor to its power schedule.
        """
        schedules: dict = {}
        for d, flex_model_d in enumerate(flex_model):
            power_series = ems_schedule[d]  # in MW; consumption is positive
            StorageScheduler._split_schedule_over_output_sensors(
                flex_model_d, power_series, schedules
            )
        return schedules

    @staticmethod
    def _split_schedule_over_output_sensors(
        flex_model_d: dict,
        power_series: pd.Series,
        schedules: dict,
    ) -> None:
        """Save a power schedule (in MW, consumption positive) to the output sensor(s)
        (``consumption``/``production``) defined on a single flex-model entry, in-place
        on ``schedules`` (mapping output sensor -> power schedule).

        Follows the same conventions as :func:`_build_consumption_production_schedules`:

        - **Only** ``consumption`` **sensor defined**: the full power schedule is written to that
          sensor using the scheduler's native sign convention (consumption positive, production
          negative). ``make_schedule`` applies no further sign change because the sensor already
          has ``consumption_is_positive=True``.
        - **Only** ``production`` **sensor defined**: the full power schedule is written to that
          sensor in the scheduler's native sign convention (consumption positive, production
          negative). ``make_schedule`` inverts the sign based on the sensor's
          ``consumption_is_positive=False`` attribute so that production is stored as positive values.
        - **Both** ``consumption`` **and** ``production`` **sensors defined**: only the non-negative
          part of the schedule (charging / consuming) is written to the consumption sensor, and only
          the non-positive part (discharging / producing, still as negative values) is written to
          the production sensor. ``make_schedule`` inverts the sign for the production sensor.

        Unit conversion from MW to each sensor's unit is applied.
        """
        consumption_field = flex_model_d.get("consumption")
        production_field = flex_model_d.get("production")
        consumption_sensor = (
            consumption_field["sensor"]
            if isinstance(consumption_field, dict) and "sensor" in consumption_field
            else None
        )
        production_sensor = (
            production_field["sensor"]
            if isinstance(production_field, dict) and "sensor" in production_field
            else None
        )
        if consumption_sensor is None and production_sensor is None:
            return
        if consumption_sensor is not None and production_sensor is None:
            # Full power profile on the consumption sensor (consumption positive, production negative).
            schedules[consumption_sensor] = convert_units(
                power_series,
                "MW",
                consumption_sensor.unit,
                event_resolution=duration_of_events_around(
                    power_series, consumption_sensor
                ),
            )
        elif production_sensor is not None and consumption_sensor is None:
            # Full power profile on the production sensor in native scheduler convention.
            # make_schedule inverts the sign via consumption_is_positive=False on the sensor.
            schedules[production_sensor] = convert_units(
                power_series,
                "MW",
                production_sensor.unit,
                event_resolution=duration_of_events_around(
                    power_series, production_sensor
                ),
            )
        else:
            # Both sensors defined: clip to non-negative (consumption) and non-positive (production) parts.
            # make_schedule inverts the sign for the production sensor via consumption_is_positive=False.
            schedules[consumption_sensor] = convert_units(
                power_series.clip(lower=0),
                "MW",
                consumption_sensor.unit,
                event_resolution=duration_of_events_around(
                    power_series.clip(lower=0), consumption_sensor
                ),
            )
            schedules[production_sensor] = convert_units(
                power_series.clip(upper=0),
                "MW",
                production_sensor.unit,
                event_resolution=duration_of_events_around(
                    power_series.clip(upper=0), production_sensor
                ),
            )

    def _reconstruct_commodity_to_devices(self) -> dict[str, list[int]]:
        """Return the mapping of commodity -> device indices, as enumerated by the device inventory.

        Device enumeration order (the inventory's canonical order, also used by `_prepare()`):
            1. flexible devices (from the flex-model), in order,
            2. top-level (electricity) inflexible devices, in order,
            3. each commodity context's own inflexible devices, in the order the
               commodity contexts are given
               (within each context, fields are read in INFLEXIBLE_DEVICE_FIELDS order).

        The returned device indices line up with entries of `ems_schedule` /
        `device_constraints`.
        """
        inventory = self.device_inventory
        if inventory is None:
            # Fallback (e.g. bare schedulers in tests): classify the stored device
            # models, or failing that, the flex-model itself.
            flex_model = getattr(self, "_device_models", None)
            if flex_model is None:
                flex_model = (
                    self.flex_model.copy()
                    if isinstance(self.flex_model, dict)
                    else [fm for fm in self.flex_model if fm.get("sensor") is not None]
                )
            inventory = DeviceInventory.from_flex_config(
                flex_model, self.flex_context, sensor=getattr(self, "sensor", None)
            )
        return inventory.commodity_to_devices

    def _electricity_device_indices(self) -> list[int]:
        """Return the device indices (flexible and inflexible) belonging to the electricity commodity."""
        return self._reconstruct_commodity_to_devices().get("electricity", [])

    def _compute_commodity_aggregate_schedules(
        self,
        storage_schedule: dict,
        ems_schedule: pd.DataFrame,
    ) -> None:
        """Compute per-commodity aggregate power flows for aggregate-consumption and aggregate-production sensors.

        This method populates the storage_schedule dict with aggregate schedules for each commodity
        that defines aggregate-consumption and/or aggregate-production sensors in its commodity context.

        The sign convention and split logic follows the same pattern as _build_consumption_production_schedules:
        - Only aggregate-consumption defined: full aggregate schedule (consumption +, production -)
        - Only aggregate-production defined: full aggregate schedule (consumption +, production -)
          (sign will be flipped by make_schedule based on consumption_is_positive=False)
        - Both defined: consumption sensor gets non-negative part, production sensor gets non-positive part
          (sign will be flipped for production by make_schedule)

        For backwards compatibility, when no commodity_contexts are defined, all devices are treated
        as electricity devices and use the top-level flex-context fields.

        :param storage_schedule: Dict to populate with aggregate schedules (will be modified in-place)
        :param ems_schedule:     DataFrame of per-device power schedules in MW (consumption positive)
        """
        commodity_to_devices = self._reconstruct_commodity_to_devices()

        # Get commodity contexts (handles backwards compatibility)
        commodity_contexts = self._get_commodity_contexts(commodity_to_devices)

        # Process each commodity
        for commodity, devices in commodity_to_devices.items():
            commodity_context = commodity_contexts.get(commodity, {})

            # Get aggregate sensors for this commodity
            aggregate_consumption_field = commodity_context.get("aggregate_consumption")
            aggregate_production_field = commodity_context.get("aggregate_production")

            # Extract sensor objects
            aggregate_consumption_sensor = (
                aggregate_consumption_field.get("sensor")
                if isinstance(aggregate_consumption_field, dict)
                and "sensor" in aggregate_consumption_field
                else None
            )
            aggregate_production_sensor = (
                aggregate_production_field.get("sensor")
                if isinstance(aggregate_production_field, dict)
                and "sensor" in aggregate_production_field
                else None
            )

            # Skip if no aggregate sensors defined for this commodity
            if (
                aggregate_consumption_sensor is None
                and aggregate_production_sensor is None
            ):
                continue

            # Sum the schedules for all devices in this commodity
            # ems_schedule is a list of Series, one per device
            device_indices = [d for d in devices if d < len(ems_schedule)]

            # If no devices contribute to this commodity's aggregate, skip it
            # (e.g., heat commodity with no heat devices)
            if not device_indices:
                continue

            commodity_aggregate = sum(ems_schedule[d] for d in device_indices)

            # Apply split logic based on which sensors are defined
            if (
                aggregate_consumption_sensor is not None
                and aggregate_production_sensor is None
            ):
                # Only consumption sensor: full aggregate schedule
                # (consumption positive, production negative)
                storage_schedule[aggregate_consumption_sensor] = commodity_aggregate

            elif (
                aggregate_production_sensor is not None
                and aggregate_consumption_sensor is None
            ):
                # Only production sensor: full aggregate schedule in native convention
                # make_schedule will flip the sign via consumption_is_positive=False
                storage_schedule[aggregate_production_sensor] = commodity_aggregate

            else:
                # Both sensors defined: split into consumption (>=0) and production (<=0) parts
                # make_schedule will flip the sign for production sensor via consumption_is_positive=False
                storage_schedule[aggregate_consumption_sensor] = (
                    commodity_aggregate.clip(lower=0)
                )
                storage_schedule[aggregate_production_sensor] = (
                    commodity_aggregate.clip(upper=0)
                )

    @staticmethod
    def _merge_group_output_schedules(
        consumption_production_schedule: dict, group_output_schedules: dict
    ) -> None:
        """Merge group output schedules (already unit-converted) into
        ``consumption_production_schedule`` in-place, avoiding overwrite of a device's
        own output sensor with a group's."""
        for out_sensor, out_schedule in group_output_schedules.items():
            if out_sensor in consumption_production_schedule:
                raise ValueError(
                    f"Sensor {out_sensor.id} is used as an output sensor both by a "
                    "device and by a group; a sensor cannot be both."
                )
            consumption_production_schedule[out_sensor] = out_schedule

    def _add_group_schedules(
        self, storage_schedule: dict, ems_schedule: list[pd.Series]
    ) -> dict:
        """Compute each group's aggregate power schedule, in which each member counts for its share.

        - Sensor-referenced groups: the aggregate is recorded under the group's own power
          sensor (as before), added in-place to ``storage_schedule`` (still in MW,
          native scheduler convention; unit conversion happens later, alongside other
          device sensors).
        - Asset-referenced groups: the group entry defines no power sensor of its own;
          instead, the aggregate is recorded via the group entry's own ``consumption``/
          ``production`` output sensors, if defined.
        - Either kind of group may additionally define ``consumption``/``production``
          output sensors, in which case the aggregate is also split and recorded there.

        The ``consumption``/``production`` output schedules are returned separately
        (already unit-converted, like ``_build_consumption_production_schedules``)
        rather than added to ``storage_schedule``, to avoid double unit conversion.

        :returns: Dict mapping each group output sensor to its power schedule.
        """
        group_models = getattr(self, "_group_models", None) or {}
        group_device_shares = getattr(self, "_group_device_shares", None) or {}
        group_output_schedules: dict = {}
        for group_key, member_shares in group_device_shares.items():
            group_entry = group_models.get(group_key)
            if group_entry is None or not member_shares:
                continue
            group_aggregate = pd.concat(
                [ems_schedule[d] * share for d, share in member_shares.items()],
                axis=1,
            ).sum(axis=1)

            group_sensor = group_entry.get("sensor")
            if group_sensor is not None:
                if group_sensor in storage_schedule:
                    raise ValueError(
                        f"Sensor {group_sensor.id} is used both as a device sensor "
                        "and as a group sensor; a sensor cannot be both."
                    )
                storage_schedule[group_sensor] = group_aggregate

            # For both sensor-ref and asset-ref groups, also honor any consumption/
            # production output sensors defined on the group entry itself.
            self._split_schedule_over_output_sensors(
                group_entry, group_aggregate, group_output_schedules
            )
        return group_output_schedules

    @staticmethod
    def _flow_to_stock_change(
        power: np.ndarray, eta_up: np.ndarray, eta_down: np.ndarray
    ) -> np.ndarray:
        """Map device power (MW, consumption positive) to a per-slot stock change.

        Applies the charging efficiency to consumed flows and the (inverse)
        discharging efficiency to produced flows, mirroring the LP's stock accounting.
        """
        return np.clip(power, 0, None) * eta_up + np.clip(power, None, 0) / eta_down

    @staticmethod
    def _stock_change_to_flow(
        change: np.ndarray, eta_up: np.ndarray, eta_down: np.ndarray
    ) -> np.ndarray:
        """Map a per-slot stock change to the device power (MW, consumption positive) that brings it about.

        The inverse of :meth:`_flow_to_stock_change`.
        """
        return np.where(change >= 0, change / eta_up, change * eta_down)

    @staticmethod
    def _own_power_bounds(constraints: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
        """Per slot, the least and greatest power the device's own constraints allow (MW, infinite where they set none)."""
        dmax = constraints["derivative max"].astype(float).to_numpy()
        dmin = constraints["derivative min"].astype(float).to_numpy()
        deq = constraints["derivative equals"].astype(float).to_numpy()
        hi = np.where(np.isnan(dmax), np.inf, dmax)
        lo = np.where(np.isnan(dmin), -np.inf, dmin)
        hi = np.where(np.isnan(deq), hi, np.fmin(hi, deq))
        lo = np.where(np.isnan(deq), lo, np.fmax(lo, deq))
        return lo, hi

    @staticmethod
    def _bands_with_own_efficiency(constraints: pd.DataFrame) -> list[PowerBand]:
        """The device's operation modes if any of them converts at an efficiency of its own, or else an empty list."""
        bands = constraints.attrs.get("operation_modes") or []
        return bands if any(band.has_own_efficiency for band in bands) else []

    def _stock_reachability_band(
        self,
        d: int,
        ems_schedule: list[pd.Series],
        device_constraints: list[pd.DataFrame],
        initial_stock: list[float],
        power_lo: np.ndarray,
        power_hi: np.ndarray,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Per-slot power bounds for device ``d`` such that its stock constraints stay reachable.

        One-slot deviation analysis: for each slot t we assume the device deviates from its planned power only in slot t,
        after which it may re-plan freely within its own per-slot power band (``power_lo``/``power_hi``).
        The stock reached at the end of slot t must lie in the backward-propagated "safe set",
        from which all remaining stock minima, maxima and targets (of the device's stock group) remain reachable.
        Sustained (multi-slot) simultaneous deviations of several devices may still need tighter bounds;
        deriving those is left for a later revision (e.g. via extra LP solves).

        Stock bounds live on the first device of the device's stock group; deviations of any group member move the shared stock.
        Other group members are held to their planned schedules.

        Storage-efficiency decay is propagated consistently with ``apply_stock_changes_and_losses`` (``how="linear"``).

        :returns: (lo, hi) arrays of power bounds in MW (may be ±inf where unconstrained).
        """
        y_min, y_max = self._reachable_stock_changes(
            d, ems_schedule, device_constraints, initial_stock, power_lo, power_hi
        )
        # Invert the piecewise-linear flow-to-stock map to obtain power bounds.
        eta_up_d, eta_down_d = (
            device_constraints[d][column].astype(float).fillna(1).to_numpy()
            for column in ("derivative up efficiency", "derivative down efficiency")
        )
        lo = self._stock_change_to_flow(y_min, eta_up_d, eta_down_d)
        hi = self._stock_change_to_flow(y_max, eta_up_d, eta_down_d)
        return lo, hi

    def _reachable_stock_changes(
        self,
        d: int,
        ems_schedule: list[pd.Series],
        device_constraints: list[pd.DataFrame],
        initial_stock: list[float],
        power_lo: np.ndarray,
        power_hi: np.ndarray,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Per slot, the least and greatest stock change that device ``d``'s own flow may bring about, such that its stock constraints stay reachable.

        See :meth:`_stock_reachability_band`, which expresses them as power.
        """
        n = len(ems_schedule[d])

        # Find the stock group of this device (default: the device by itself).
        group_devices = [d]
        for devices in (self.stock_groups or {}).values():
            if d in devices:
                group_devices = list(devices)
                break
        d0 = group_devices[0]
        dcg = device_constraints[d0]
        # Soft limits narrow the band like hard ones (see `reaction_stock_limits` in `_prepare`).
        limits = dcg.attrs.get("reaction_stock_limits", dcg)

        # Effective per-slot stock bounds, replicating the LP's device_max_select /
        # device_min_select logic (soc-targets clamp the min/max bounds).
        smax = limits["max"].astype(float).to_numpy()
        smin = limits["min"].astype(float).to_numpy()
        seq = limits["equals"].astype(float).to_numpy()
        seq_max = np.where(np.isnan(seq), np.nan, np.fmax(seq, smin))
        seq_min = np.where(np.isnan(seq), np.nan, np.fmin(seq, smax))
        eff_max = np.where(
            np.isnan(smax) & np.isnan(seq), np.inf, np.fmin(smax, seq_max)
        )
        eff_min = np.where(
            np.isnan(smin) & np.isnan(seq), -np.inf, np.fmax(smin, seq_min)
        )

        initial = initial_stock[d0]
        # Absolute stock bounds (the LP bounds the stock change relative to the initial
        # stock; stock units are such that x MW sustained for one slot changes the
        # stock by x units).
        b_min = initial + eff_min
        b_max = initial + eff_max

        effs = dcg["efficiency"].astype(float).fillna(1).to_numpy()
        with np.errstate(divide="ignore", invalid="ignore"):
            ceff = np.where(effs == 1, 1.0, (effs - 1) / np.log(effs))

        eta_up_d = (
            device_constraints[d]["derivative up efficiency"]
            .astype(float)
            .fillna(1)
            .to_numpy()
        )
        eta_down_d = (
            device_constraints[d]["derivative down efficiency"]
            .astype(float)
            .fillna(1)
            .to_numpy()
        )

        # Per-slot stock-change contributions of everything except device d's power:
        # the planned flows of the other group members, plus all stock deltas.
        other = np.zeros(n)
        for k in group_devices:
            other += (
                device_constraints[k]["stock delta"].astype(float).fillna(0).to_numpy()
            )
            if k == d:
                continue
            other += self._flow_to_stock_change(
                ems_schedule[k].to_numpy(dtype=float),
                device_constraints[k]["derivative up efficiency"]
                .astype(float)
                .fillna(1)
                .to_numpy(),
                device_constraints[k]["derivative down efficiency"]
                .astype(float)
                .fillna(1)
                .to_numpy(),
            )

        # Device d's stock-change range in a continuation slot, given its power band,
        # in which it may run in any of its operation modes.
        bands = self._bands_with_own_efficiency(device_constraints[d])
        with np.errstate(invalid="ignore"):
            if bands:
                change_min, change_max = banded_stock_change_interval(
                    bands, power_lo, power_hi
                )
            else:
                change_min = self._flow_to_stock_change(power_lo, eta_up_d, eta_down_d)
                change_max = self._flow_to_stock_change(power_hi, eta_up_d, eta_down_d)
            change_min = change_min + other
            change_max = change_max + other

        # Planned absolute stock trajectory of the group.
        planned_changes = other + self._flow_to_stock_change(
            ems_schedule[d].to_numpy(dtype=float), eta_up_d, eta_down_d
        )
        stocks = apply_stock_changes_and_losses(
            initial, list(planned_changes), list(effs)
        )
        planned_stock = np.array(stocks[1:])  # stock at the end of each slot

        # Backward-propagate safe stock intervals A_k (stock at the end of slot k from
        # which all remaining stock constraints can still be met):
        #   A_{n-1} = [b_min, b_max]_{n-1}
        #   A_k = [b_min, b_max]_k ∩ preimage of A_{k+1} under one continuation step,
        # where a step maps stock T to T * eff + change * c(eff), change in
        # [change_min, change_max].
        a_min = np.empty(n)
        a_max = np.empty(n)
        a_min[n - 1] = b_min[n - 1]
        a_max[n - 1] = b_max[n - 1]
        for k in range(n - 2, -1, -1):
            a_min[k] = max(
                b_min[k], (a_min[k + 1] - change_max[k + 1] * ceff[k + 1]) / effs[k + 1]
            )
            a_max[k] = min(
                b_max[k], (a_max[k + 1] - change_min[k + 1] * ceff[k + 1]) / effs[k + 1]
            )

        # For a deviation x in slot t, the stock at the end of slot t is
        # T_{t-1} * eff_t + (f(x) + other_t) * c(eff_t), which must lie in A_t.
        previous_stock = np.concatenate([[initial], planned_stock[:-1]])
        with np.errstate(invalid="ignore"):
            y_max = (a_max - previous_stock * effs) / ceff - other
            y_min = (a_min - previous_stock * effs) / ceff - other
        return y_min, y_max

    @staticmethod
    def _direction_bounds(
        p: float, directions: set[str], tolerance: float
    ) -> tuple[float, float]:
        """The power bounds a device may move within, given its planned power ``p`` and the directions it can respond in.

        ``consumption-up`` and ``production-down`` open the range above ``p``, each on its own half-axis,
        and ``consumption-down`` and ``production-up`` open the range below ``p``.
        """
        lo_dir, hi_dir = p, p
        if p > tolerance:
            if "consumption-down" in directions:
                lo_dir = -np.inf if "production-up" in directions else 0.0
            if "consumption-up" in directions:
                hi_dir = np.inf
        elif p < -tolerance:
            if "production-down" in directions:
                hi_dir = np.inf if "consumption-up" in directions else 0.0
            if "production-up" in directions:
                lo_dir = -np.inf
        else:
            if "consumption-up" in directions:
                hi_dir = np.inf
            if "production-up" in directions:
                lo_dir = -np.inf
        return lo_dir, hi_dir

    @staticmethod
    def _cut_to_directions(
        ranges: list[tuple[float, float]],
        p: float,
        directions: set[str],
        tolerance: float,
    ) -> list[tuple[float, float]]:
        """Cut power ranges to the directions a device may move in from its planned power ``p`` (see :meth:`_direction_bounds`).

        Ranges left empty by the cut are dropped; a range holding ``p`` keeps holding it.
        """
        lo_dir, hi_dir = StorageScheduler._direction_bounds(p, directions, tolerance)
        cut_ranges = [
            (max(range_lo, lo_dir), min(range_hi, hi_dir))
            for range_lo, range_hi in ranges
        ]
        return [
            (range_lo, range_hi)
            for range_lo, range_hi in cut_ranges
            if range_lo <= range_hi + tolerance
        ]

    @staticmethod
    def _response_band(
        p: float,
        lo: float,
        hi: float,
        modes: list[PowerBand] | list[tuple[float, float]] | None,
        directions: set[str],
        tolerance: float,
    ) -> list[tuple[float, float]]:
        """The power ranges a device may move within during one slot, given its planned power ``p``.

        Starts from the device's own bounds ``[lo, hi]`` (MW, consumption positive),
        cut to the directions the device can respond in (see :meth:`_direction_bounds`).
        The result is then split by the device's operation modes, so that no range spans a hole between two modes.
        The range holding ``p`` is widened to include ``p`` exactly, against numerical noise in the plan.

        :returns: A sorted list of disjoint (min, max) ranges, one of which contains ``p``.
        """
        candidate_ranges = [(lo, hi)]
        if modes:
            candidate_ranges = [
                (max(mode_lo, lo), min(mode_hi, hi)) for mode_lo, mode_hi, *_ in modes
            ]
        ranges = sorted(
            StorageScheduler._cut_to_directions(
                candidate_ranges, p, directions, tolerance
            )
        )
        # Make sure one range holds the planned power, widening the nearest one if the plan sits just outside it.
        if not any(
            range_lo - tolerance <= p <= range_hi + tolerance
            for range_lo, range_hi in ranges
        ):
            if not ranges:
                ranges = [(p, p)]
            else:
                nearest = min(
                    range(len(ranges)),
                    key=lambda i: min(abs(p - ranges[i][0]), abs(p - ranges[i][1])),
                )
                ranges[nearest] = (
                    min(ranges[nearest][0], p),
                    max(ranges[nearest][1], p),
                )
        ranges = [
            (
                (min(range_lo, p), max(range_hi, p))
                if range_lo - tolerance <= p <= range_hi + tolerance
                else (range_lo, range_hi)
            )
            for range_lo, range_hi in ranges
        ]
        # Merge ranges that touch, such as an off mode and a mode starting at zero.
        return _join_ranges(ranges, tolerance)

    @staticmethod
    def _mode_shaped_miss(
        ranges: list[tuple[float, float]],
        balancing_power: float,
        plan: float,
        tolerance: float,
    ) -> bool:
        """Whether a plan misses the balancing power only because the device's modes leave a gap there.

        That is the case when the power that would balance the connection lies strictly inside a gap between two ranges,
        and the plan sits at an edge of that gap (the planner's nearest feasible point).
        """
        for (_, previous_hi), (next_lo, _) in zip(ranges, ranges[1:]):
            if previous_hi + tolerance < balancing_power < next_lo - tolerance and (
                abs(plan - previous_hi) <= tolerance or abs(plan - next_lo) <= tolerance
            ):
                return True
        return False

    #: Not a price: a hard site capacity has none.
    #: It is the sentinel slope (per MW) that marks a hard site capacity among the connection's kinks, high enough that no finite price outweighs it.
    #: A response curve treats such a kink as a constraint, which it orders before any cost (see :meth:`_response_curve`),
    #: but the least costs of the later devices in a chain (see :meth:`_downstream_costs`) are one sum, so there the sentinel is what keeps them within the capacity.
    #: It also stands for the value of energy a device cannot use (or miss) at any price (see :meth:`_device_energy_values`).
    HARD_KINK_PRICE = 1e9

    #: Whether a response curve weighs the connection's cost against the device's own marginal value of energy (see :meth:`_device_energy_values`),
    #: rather than taking the plan's marginal price for it, with a capacity at the plan counted one way for a device without a stock.
    #: ``True`` values a stock by the best one-device exchange the plan leaves it.
    CURVE_DEVICE_VALUES = True

    #: How the response curves of a chain of reacting devices relate (only with :attr:`CURVE_DEVICE_VALUES`):
    #: ``"series"`` builds each device's curve with the other devices at their plans, and the client walks the chain in flex-model order;
    #: ``"joint"`` builds each device's curve with the devices after it in the chain taken into account (see :meth:`_downstream_costs`),
    #: so that walking the chain in flex-model order gives the chain's joint optimum.
    CURVE_CHAIN = "joint"

    #: Whether a device's value of energy is piecewise in how much it moves (only with :attr:`CURVE_DEVICE_VALUES` set to ``True``):
    #: each exchange the plan leaves it is open only up to what its other slot can move and what its stock can hold in between,
    #: so beyond that, the next best exchange sets the value (see :meth:`_device_energy_value_kinks`).
    #: Without it, the best exchange's value holds however much the device moves.
    CURVE_VALUE_STEPS = True

    #: Whether a response curve checks that each of its segments gives the best setpoint at its midpoint and just inside both ends, and raises :class:`ResponseCurveSegmentError` where one does not.
    #: The segments are straight as long as the breakpoints the builder enumerates are complete (see :meth:`_kink_deviations`), so this is off in production;
    #: the tests switch it on, so that every curve a test builds is checked.
    CHECK_CURVE_SEGMENTS = False

    @staticmethod
    def _connection_cost(
        connection_power: float,
        planned_connection_power: float,
        kinks: list[tuple[float, ...]],
        tolerance: float,
    ) -> float:
        """The cost of a connection power relative to the plan's own marginal price, which is zero between the kinks around the planned connection power.

        Each kink adds its slope beyond it, away from the planned connection power.
        A kink at the planned connection power adds it both ways, unless it is given as ``(position, slope, side)``:
        then it adds its slope only beyond it (``side`` 1 above, -1 below).
        That is for a device without a stock, such as a PV panel, at a capacity: moving back within it stores nothing for later, so it gains nothing,
        whereas a device with a stock that the plan holds at a capacity values the energy beyond the price it pays there (see :meth:`_kink_slopes`).
        Off the kinks, the plan traded the connection against its devices at one marginal price, so moving between the kinks around it costs nothing more.
        """
        cost = 0.0
        for position, slope, *side in kinks:
            if position > planned_connection_power + tolerance:
                cost += slope * max(connection_power - position, 0.0)
            elif position < planned_connection_power - tolerance:
                cost += slope * max(position - connection_power, 0.0)
            elif side and side[0]:
                cost += slope * max(side[0] * (connection_power - position), 0.0)
            else:
                cost += slope * abs(connection_power - position)
        return cost

    @staticmethod
    def _response_curve(  # noqa: C901
        ranges: list[tuple[float, float]],
        p: float,
        planned_connection_power: float,
        kinks: list[tuple[float, float]],
        tolerance: float,
        device_kinks: list[tuple[float, float]] = (),
        energy_value: tuple[float, float, float, float] | None = None,
        downstream: list[dict] = (),
        own_costs: list[ConvexPWL] | None = None,
    ) -> tuple[list[float], list[float]]:
        """A device's setpoint as a function of the deviation ``dev = m_uncontrolled - reference`` it sees, as breakpoints ``(deviations, powers)``.

        For each deviation, the setpoint is the power within the device's ranges (its modes, with the holes between them) that minimises the cost of every commitment it moves (see :meth:`_connection_cost`),
        with every kink at once: the price kink, hard site capacities, breach-priced ones and custom commitments at the connection, each as ``(position, slope)`` in connection power,
        and the kinks of commitments on a group of devices the device belongs to (a soft intermediate constraint, or a custom commitment scoped to some devices), as ``device_kinks`` in the device's own power.
        A deviation of the uncontrolled power moves the connection, but not a group of devices: the group's flow only moves with the device itself (the other devices are taken to keep their plans).
        Among powers of equal cost, the one nearest the plan wins, so a deviation between the kinks around the plan passes.
        A hard site capacity (a kink at :attr:`HARD_KINK_PRICE`) is a constraint, not a price: no setpoint takes the connection (after the later devices in the chain) past it where another setpoint keeps it within,
        however much the device values its energy; where none can, the setpoint that crosses it least wins.
        So, at a hard capacity, a device jumps to its next mode exactly where its current mode's top (or bottom) stops keeping the connection within it;
        at a breach-priced one, where the breach costs as much as over-absorbing past another kink; on the price kink, halfway across the hole.

        The curve is linear between breakpoints and flat beyond its ends; a repeated deviation is a jump, and right at it the power on the side of zero deviation applies.
        No segment between two distinct deviations runs through a hole: each stays within one range.

        :param ranges:                    The device's band: sorted, disjoint ``(min, max)`` ranges (MW).
        :param p:                         The device's planned power (MW), within one of the ranges.
        :param planned_connection_power:  The connection power the reference implies (MW).
        :param kinks:                     The connection's kinks, as ``(position, slope)`` (MW, price per MW).
        :param tolerance:                 Float tolerance (MW).
        :param device_kinks:              The kinks of the commitments on groups the device belongs to, as ``(position, slope)``, the position in the device's power (MW, price per MW).
        :param energy_value:              The device's marginal value of energy, as ``(slope_below, slope_above, value_up, value_down)`` (price per MW), see :meth:`_device_energy_values`:
                                          ``slope_below`` and ``slope_above`` are the connection's marginal prices just below and just above the planned connection power,
                                          ``value_up`` is what the device gains per MW it takes beyond its plan, and ``value_down`` what it loses per MW it takes less.
                                          With it, the cost is the connection's cost less the device's value, rather than the connection's cost relative to the plan's marginal price:
                                          measured from a reference price ``r`` between the two slopes, the kinks at the planned connection power cost ``slope_above - r`` per MW above it and ``r - slope_below`` per MW below it,
                                          and the device's own value tilts the cost by ``r - value_up`` per MW above its plan and ``r - value_down`` per MW below it.
                                          So a device at one of its own bounds, whose value the plan does not pin to the connection's price, moves only where that pays.
                                          Without it, the plan's marginal price stands for the device's value (see :meth:`_connection_cost`).
        :param downstream:                The devices after this one in the chain, each as a dict with its ``ranges``, plan ``p``, values ``value_up`` and ``value_down`` (see ``energy_value``) and ``device_kinks``.
                                          With them (and ``energy_value``), the connection's cost is replaced by the least cost the later devices can make of it (see :func:`chain_costs`),
                                          so the device absorbs only what they cannot absorb for less, and its curve is its share of the chain's joint optimum.
                                          Without them, the other devices are taken to keep their plans.
        :param own_costs:                 Per range, what each power in it costs the device itself, next to the connection's cost (see :meth:`_device_setpoint_costs`):
                                          for a device whose operation modes convert at efficiencies of their own, which no value per MW beyond its plan can express.
                                          With them (and ``energy_value``, for the connection's marginal prices), ``value_up`` and ``value_down`` are not used, and ranges may touch or overlap.
        :returns:                         The breakpoints, as a list of deviations (ascending) and a list of powers (MW).
        """
        if StorageScheduler.CHECK_CURVE_SEGMENTS:
            StorageScheduler._check_curve_costs(
                ranges, kinks, device_kinks, energy_value, downstream, own_costs
            )
        # The hard site capacities, as the highest and lowest connection power they allow, before the kinks at the plan are replaced below.
        hard_max = min(
            (
                kink[0]
                for kink in kinks
                if kink[1] >= StorageScheduler.HARD_KINK_PRICE
                and len(kink) > 2
                and kink[2] > 0
                and np.isfinite(kink[0])
            ),
            default=np.inf,
        )
        hard_min = max(
            (
                kink[0]
                for kink in kinks
                if kink[1] >= StorageScheduler.HARD_KINK_PRICE
                and len(kink) > 2
                and kink[2] < 0
                and np.isfinite(kink[0])
            ),
            default=-np.inf,
        )
        if energy_value is not None:
            slope_below, slope_above, value_up, value_down = energy_value
            # A reference price between the connection's slopes at the plan, as near the device's values as that allows, keeps the numbers small.
            reference_price = min(
                max(min(max(0.0, value_up), value_down), slope_below), slope_above
            )
            kinks = [
                kink[:2]
                for kink in kinks
                if abs(kink[0] - planned_connection_power) > tolerance
            ] + [
                (planned_connection_power, slope_above - reference_price, 1),
                (planned_connection_power, reference_price - slope_below, -1),
            ]
            tilt_up = reference_price - value_up
            tilt_down = reference_price - value_down
            if own_costs is not None:
                # The device's own costs take the place of its values of energy, so only the reference price is left to make up for.
                tilt_up = tilt_down = reference_price
        kinks = [kink for kink in kinks if np.isfinite(kink[0]) and kink[1] > 0]
        device_kinks = [
            kink for kink in device_kinks if np.isfinite(kink[0]) and kink[1] > 0
        ]
        offset = planned_connection_power - p

        # With later devices in the chain, the connection's cost becomes the least cost they can make of it, per combination of their ranges.
        chain = None
        if downstream and energy_value is not None:
            chain = StorageScheduler._downstream_costs(
                downstream,
                planned_connection_power,
                kinks,
                reference_price,
                tolerance,
            )
            if StorageScheduler.CHECK_CURVE_SEGMENTS:
                if not all(isinstance(cost, ConvexPWL) for cost in chain):
                    raise TypeError(
                        f"The later devices' least costs must be convex piecewise-linear (ConvexPWL), whose breakpoints the curve enumerates: {chain}."
                    )
        # Per combination of the later devices' ranges (in the order of :func:`chain_costs`), how far they can move the connection down and up from their plans.
        room_down = [0.0]
        room_up = [0.0]
        if chain is not None:
            combinations = list(
                itertools.product(*[device["ranges"] for device in downstream])
            )
            room_down = [
                sum(
                    lo - device["p"] for (lo, _), device in zip(combination, downstream)
                )
                for combination in combinations
            ] or [0.0]
            room_up = [
                sum(
                    hi - device["p"] for (_, hi), device in zip(combination, downstream)
                )
                for combination in combinations
            ] or [0.0]

        def hard_breach(z: np.ndarray, c: int) -> np.ndarray:
            """How far the connection power (after the later devices of combination ``c`` move as far as they can) crosses a hard site capacity."""
            return np.maximum(z + room_down[c] - hard_max, 0.0) + np.maximum(
                hard_min - (z + room_up[c]), 0.0
            )

        # The options per range (and, with later devices, per combination of their ranges), and the range each belongs to.
        keys = [
            (i, c)
            for i in range(len(ranges))
            for c in range(len(chain) if chain is not None else 1)
        ]
        key_range = [i for i, _ in keys]

        def connection_costs(
            z: np.ndarray, planned: float, kink_list
        ) -> tuple[np.ndarray, np.ndarray]:
            """:meth:`_connection_cost` for an array of connection powers, and the sum of the slopes of the kinks that add to each cost (for its rounding error)."""
            cost = np.zeros_like(z)
            slopes = np.zeros_like(z)
            for position, slope, *side in kink_list:
                if position > planned + tolerance:
                    distance = np.maximum(z - position, 0.0)
                elif position < planned - tolerance:
                    distance = np.maximum(position - z, 0.0)
                elif side and side[0]:
                    distance = np.maximum(side[0] * (z - position), 0.0)
                else:
                    distance = np.abs(z - position)
                cost += slope * distance
                slopes += np.where(distance > 0, slope, 0.0)
            return cost, slopes

        def pwl_costs(f, z: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
            """A convex piecewise-linear cost (see :class:`~flexmeasures.data.models.planning.curve_chain.ConvexPWL`) for an array of arguments, and its slope at each (for its rounding error)."""
            xs = np.asarray(f.xs, dtype=float)
            ys = np.asarray(f.ys, dtype=float)
            # The slope of each piece, with the slopes beyond the ends (0 where the domain ends, as the cost is infinite there anyway).
            widths = np.diff(xs)
            pieces = np.divide(
                np.diff(ys), widths, out=np.zeros_like(widths), where=widths > 0
            )
            pieces = np.abs(
                np.concatenate([[f.left_slope or 0.0], pieces, [f.right_slope or 0.0]])
            )
            # Right on a breakpoint, the cost is its value exactly, which no slope multiplies.
            right_of = np.searchsorted(xs, z, side="right")
            on_breakpoint = right_of != np.searchsorted(xs, z, side="left")
            slopes = np.where(on_breakpoint, 0.0, pieces[right_of])
            cost = np.interp(z, xs, ys)
            below, above = z < xs[0], z > xs[-1]
            cost = np.where(
                below,
                (
                    ys[0] + f.left_slope * (z - xs[0])
                    if f.left_slope is not None
                    else np.inf
                ),
                cost,
            )
            cost = np.where(
                above,
                (
                    ys[-1] + f.right_slope * (z - xs[-1])
                    if f.right_slope is not None
                    else np.inf
                ),
                cost,
            )
            return cost, slopes

        # Per key, the candidate powers that do not depend on the deviation, and the connection powers whose candidates do (shifted by it).
        static_candidates = []
        moving_candidates = []
        for i, c in keys:
            lo, hi = ranges[i]
            static_candidates.append(
                np.array(
                    [lo, hi, p]
                    + [kink[0] for kink in device_kinks]
                    + (list(own_costs[i].xs) if own_costs is not None else []),
                    dtype=float,
                )
            )
            moving_candidates.append(
                np.array(
                    [planned_connection_power]
                    + (
                        [kink[0] for kink in kinks]
                        if chain is None
                        else list(chain[c].xs)
                    )
                    + [
                        limit
                        for limit in (hard_max - room_down[c], hard_min - room_up[c])
                        if np.isfinite(limit)
                    ],
                    dtype=float,
                )
            )

        # Twice the largest power a cost is computed from (besides the deviation), which sets the size of its rounding errors.
        power_scale = 2 * max(
            [abs(p), abs(planned_connection_power)]
            + [abs(edge) for lo, hi in ranges for edge in (lo, hi)]
            + [abs(kink[0]) for kink in list(kinks) + list(device_kinks)]
            + [
                abs(position)
                for chain_cost in chain or []
                for position in chain_cost.xs
            ]
        )

        # Breaches of a hard site capacity this close count as equal: float noise, far below the tolerance,
        # so that a device leaves a mode right where it starts to cross a hard capacity, rather than up to a tolerance past it.
        breach_noise = 1e-9 * max(1.0, power_scale)

        # How many times their rounding errors two costs may differ and still count as equal.
        # That leaves headroom for the roundings the errors leave out (summing several terms, interpolating a chain's breakpoints, which carry rounding errors of their own).
        # It is bounded on both sides: with the segment check on, as in the tests, the curve, reaction and linearity tests pass with any factor from 4 to 1e3;
        # at 2, a near-tie is missed as a breakpoint, and at 1e4, costs that really differ are tied, and either way a segment is not straight.
        rounding_headroom = 16

        def options_many(
            deviations: np.ndarray,
            within: tuple[np.ndarray, np.ndarray] | None = None,
        ) -> tuple[
            np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray
        ]:
            """Per deviation and per range (and combination of the later devices' ranges), its best power, that power's cost, its tie-break, its breach of a hard site capacity, its cost's rounding error and which candidate it is (see `candidate_powers`), as arrays ``(cost, tie, power, breach, error, candidate)`` of shape (deviations, keys).

            The best power crosses a hard site capacity least; among those, the cost is convex and piecewise linear in the device's power,
            so its minimum within a range lies at a range end, at a kink, at a hard capacity, or (where it is flat) nearest the plan.
            Costs within their rounding errors of each other count as equal (see `ties_within_error`), and so do breaches within float noise of each other.

            With ``within``, a lowest and highest power per deviation, only the powers between those count: a range without any costs infinitely much.
            """
            x = np.asarray(deviations, dtype=float)[:, None] + offset
            costs = np.empty((x.shape[0], len(keys)))
            ties = np.empty_like(costs)
            powers = np.empty_like(costs)
            breaches = np.empty_like(costs)
            errors = np.empty_like(costs)
            picks = np.empty(costs.shape, dtype=int)
            rows = np.arange(x.shape[0])
            for key, (i, c) in enumerate(keys):
                lo, hi = ranges[i]
                if within is not None:
                    lo = np.maximum(lo, within[0])[:, None]
                    hi = np.minimum(hi, within[1])[:, None]
                unclipped = np.concatenate(
                    [
                        np.broadcast_to(
                            static_candidates[key],
                            (x.shape[0], len(static_candidates[key])),
                        ),
                        moving_candidates[key][None, :] - x,
                    ],
                    axis=1,
                )
                power = np.clip(unclipped, lo, hi)
                # A moving candidate within its range puts the connection exactly on its position, which `x + power` may miss by a rounding error,
                # and a steep kink there (a breach price, or the sentinel slope of a hard site capacity in the chain's least costs) would multiply that error into the cost.
                # So either the connection power is exact (for such a candidate) or the device's power is (for the others, which are fixed or clipped to a range end).
                moving = np.zeros(unclipped.shape, dtype=bool)
                moving[:, len(static_candidates[key]) :] = True
                exact = moving & (unclipped == power)
                connection = np.where(
                    exact,
                    np.broadcast_to(
                        np.concatenate(
                            [
                                np.zeros(len(static_candidates[key])),
                                moving_candidates[key],
                            ]
                        ),
                        unclipped.shape,
                    ),
                    x + power,
                )
                rounding = np.spacing(np.abs(x) + power_scale)
                if chain is None:
                    cost, connection_slopes = connection_costs(
                        connection, planned_connection_power, kinks
                    )
                else:
                    cost, connection_slopes = pwl_costs(chain[c], connection)
                device_cost, device_slopes = connection_costs(power, p, device_kinks)
                cost = cost + device_cost
                if energy_value is not None:
                    cost = (
                        cost
                        + tilt_up * np.maximum(power - p, 0.0)
                        + tilt_down * np.minimum(power - p, 0.0)
                    )
                    device_slopes = device_slopes + np.where(
                        power > p,
                        abs(tilt_up),
                        np.where(power < p, abs(tilt_down), 0.0),
                    )
                if own_costs is not None:
                    own_cost, own_slopes = pwl_costs(own_costs[i], power)
                    cost = cost + own_cost
                    device_slopes = device_slopes + own_slopes
                # Each slope that adds to a cost multiplies the rounding error of its power, and summing the terms rounds the cost itself.
                finite = np.isfinite(cost)
                error = np.where(
                    finite,
                    np.where(exact, device_slopes, connection_slopes) * rounding
                    + np.spacing(np.abs(np.where(finite, cost, 0.0))),
                    0.0,
                )
                tie = np.abs(power - p)
                breach = hard_breach(connection, c)
                least = np.min(breach, axis=1, keepdims=True)
                cost = np.where(breach <= least + breach_noise, cost, np.inf)
                j = ties_within_error(cost, error, tie)
                costs[:, key] = cost[rows, j]
                ties[:, key] = tie[rows, j]
                powers[:, key] = power[rows, j]
                breaches[:, key] = breach[rows, j]
                errors[:, key] = error[rows, j]
                picks[:, key] = j
                if within is not None:
                    outside = (lo > hi)[:, 0]
                    costs[outside, key] = breaches[outside, key] = np.inf
                    errors[outside, key] = 0.0
            return costs, ties, powers, breaches, errors, picks

        def candidate_powers(
            deviations: np.ndarray, chosen: np.ndarray, picks: np.ndarray
        ) -> np.ndarray:
            """Per deviation, the power of one candidate (a column of the candidates in `options_many`) of one key, clipped to the key's range."""
            powers = np.empty(len(deviations))
            for k, (deviation, key, pick) in enumerate(zip(deviations, chosen, picks)):
                static = static_candidates[key]
                if pick < len(static):
                    power = static[pick]
                else:
                    power = moving_candidates[key][pick - len(static)] - (
                        deviation + offset
                    )
                powers[k] = np.clip(power, *ranges[key_range[key]])
            return powers

        def ties_within_error(
            costs: np.ndarray, errors: np.ndarray, ties: np.ndarray
        ) -> np.ndarray:
            """Per row, the column with the lowest cost, and among the costs that differ from it by no more than their rounding errors, the one with the lowest tie-break (the first on a tie).

            Only a rounding error makes a tie: costs that really differ, however little, are no tie.
            A fixed tolerance would tie a device that values its energy a hair below the connection's price (as the preference for a full storage sooner leaves it),
            so that it would keep its plan for small deviations only, and its curve would jump there, the further the smaller the prices.
            """
            rows = np.arange(costs.shape[0])
            lowest = np.argmin(costs, axis=1)
            margin = rounding_headroom * (errors + errors[rows, lowest][:, None])
            within = costs <= costs[rows, lowest][:, None] + margin
            return np.argmin(np.where(within, ties, np.inf), axis=1)

        def best_keys(
            costs: np.ndarray,
            ties: np.ndarray,
            breaches: np.ndarray,
            errors: np.ndarray,
        ) -> np.ndarray:
            """Per deviation, among the keys that cross a hard site capacity least, the one with the lowest cost, and among costs within their rounding errors of it the lowest tie-break (the first on a tie)."""
            least = np.min(breaches, axis=1, keepdims=True)
            costs = np.where(breaches <= least + breach_noise, costs, np.inf)
            return ties_within_error(costs, errors, ties)

        # Deviations where a range's best power or cost changes slope: where one of its edges, or the plan, puts the connection on a kink.
        if chain is None:
            positions = [kink[0] for kink in kinks] + [planned_connection_power]
        else:
            positions = sorted(
                {b for cost in chain for b in cost.xs} | {planned_connection_power}
            )
        # Where a range's best power starts to cross a hard site capacity (after the later devices move as far as they can).
        positions += [
            limit
            for c in range(len(room_down))
            for limit in (hard_max - room_down[c], hard_min - room_up[c])
            if np.isfinite(limit)
        ]
        candidates = StorageScheduler._kink_deviations(
            positions,
            [p]
            + [edge for lo, hi in ranges for edge in (lo, hi)]
            + [kink[0] for kink in device_kinks]
            + [x for own_cost in own_costs or [] for x in own_cost.xs],
            offset,
        )
        # Between candidates every range's power and cost are linear in the deviation, so where two ranges' costs cross, the choice flips.
        span = max(1.0, candidates[-1] - candidates[0])
        grid = [candidates[0] - span] + candidates + [candidates[-1] + span]
        # Deviations within the tolerance of each other count as one, so the stretches between them leave no gaps.
        grid = StorageScheduler._merge_close(grid, tolerance)
        points = set(grid)
        intervals = list(zip(grid, grid[1:]))
        if intervals and len(keys) > 1:
            starts = np.array([d0 for d0, _ in intervals])
            ends = np.array([d1 for _, d1 in intervals])
            # Probed just inside each interval, where no other range ties at an end; a crossing lies on the line through the probes.
            starts = starts + 1e-9 * span
            ends = ends - 1e-9 * span
            c0, _, _, b0, *_ = options_many(starts)
            c1, _, _, b1, *_ = options_many(ends)
            # Where two ranges' costs cross, and where two ranges that both cross a hard site capacity cross it equally far.
            for v0, v1 in ((c0, c1), (b0, b1)):
                for a in range(len(keys)):
                    for b in range(a + 1, len(keys)):
                        with np.errstate(invalid="ignore"):
                            f0 = v0[:, a] - v0[:, b]
                            f1 = v1[:, a] - v1[:, b]
                            crossing = np.isfinite(f0) & np.isfinite(f1) & (f0 * f1 < 0)
                        if crossing.any():
                            points.update(
                                (
                                    starts[crossing]
                                    + (ends[crossing] - starts[crossing])
                                    * f0[crossing]
                                    / (f0[crossing] - f1[crossing])
                                ).tolist()
                            )
        points = StorageScheduler._merge_close(sorted(points), tolerance)

        segments = list(zip(points, points[1:]))
        lefts = np.array([d0 for d0, _ in segments])
        rights = np.array([d1 for _, d1 in segments])
        widths = rights - lefts
        rows = np.arange(len(segments))
        mid_costs, mid_ties, _, mid_breaches, mid_errors, mid_picks = options_many(
            lefts + 0.5 * widths
        )
        chosen = best_keys(mid_costs, mid_ties, mid_breaches, mid_errors)
        # Within a segment, the power and cost of each candidate are linear, as the points above bound every breakpoint of the convex piecewise-linear costs.
        # The least cost of a range is then linear, too, so the candidate that is best at the midpoint is among the best along the whole segment: follow that one to both ends.
        # (Looking up the best power at two points instead, and drawing a line through them, goes wrong where candidates tie:
        # rounding errors can then make the two points pick different candidates, and the line through those is best at neither end.)
        picks = mid_picks[rows, chosen]
        first_powers = candidate_powers(lefts, chosen, picks)
        last_powers = candidate_powers(rights, chosen, picks)
        if StorageScheduler.CHECK_CURVE_SEGMENTS:

            def best_option(at: np.ndarray, within=None) -> tuple[np.ndarray, ...]:
                """Per deviation, the best power of all ranges (or of those within some powers, see `options_many`), as arrays ``(cost, power, breach, error)``."""
                costs, ties, powers, breaches, errors, _ = options_many(at, within)
                best = best_keys(costs, ties, breaches, errors)
                return tuple(v[rows, best] for v in (costs, powers, breaches, errors))

            # Each segment as served must give a best power at its midpoint and just inside both ends, within a few times the tolerance;
            # otherwise a breakpoint is missing from the ones enumerated above.
            # Just inside an end means a few times the tolerance in (past a jump that a breach within the tolerance moves by as much),
            # or a millionth of the segment, past a jump that rounding errors in large costs (such as the sentinel slope of a hard capacity) move by as much.
            # A segment shorter than four such insets is not checked.
            # Several powers can cost the same (curtailing a PV panel by as much as a charger would take, say), and then any of them is right.
            # So this compares costs, not powers: the best power near the served one may cost no more than the best power of all, beyond rounding errors.
            # Beyond rounding errors means three times what makes a tie: a candidate that costs up to that much more than the best at the midpoint counts as tied there,
            # and can cost up to twice that much more at an end, as costs are linear along the segment; the third is for the rounding errors at the end itself.
            # It is the best power near the served one, as at a steep kink (a breach price, say), a power within the tolerance of the best one can still cost clearly more.
            inset = np.maximum(4 * tolerance, 1e-6 * widths)
            for at in (lefts + 0.5 * widths, lefts + inset, rights - inset):
                line = (
                    first_powers + (last_powers - first_powers) * (at - lefts) / widths
                )
                best_cost, best_power, best_breach, best_error = best_option(at)
                cost, _, breach, error = best_option(
                    at, within=(line - 4 * tolerance, line + 4 * tolerance)
                )
                excess = cost - best_cost
                missed = (breach > best_breach + breach_noise) | (
                    excess > 3 * rounding_headroom * (error + best_error)
                )
                missed[widths <= 4 * inset] = False
                if np.any(missed):
                    k = int(
                        np.argmax(np.where(missed, np.abs(best_power - line), -1.0))
                    )
                    raise ResponseCurveSegmentError(
                        f"The response segment from deviation {lefts[k]} to {rights[k]} (setpoints {first_powers[k]} to {last_powers[k]}) is off the best setpoint by {abs(best_power[k] - line[k])} at deviation {at[k]}, and costs {excess[k]} more there: "
                        f"a breakpoint is missing (ranges {ranges}, plan {p}, planned connection power {planned_connection_power}, kinks {kinks}, device kinks {device_kinks})."
                    )

        deviations: list[float] = []
        powers: list[float] = []
        for k, (d0, d1) in enumerate(segments):
            p0, p1 = float(first_powers[k]), float(last_powers[k])
            # Each segment starts exactly where the one before it ends (see `_merge_close`), so where their powers differ, the curve repeats that deviation: a jump.
            if deviations and abs(powers[-1] - p0) <= tolerance:
                deviations.pop()
                powers.pop()
            deviations += [d0, d1]
            powers += [p0, p1]
        # Drop interior points on a straight line, and the flat stretches beyond the ends.
        simplified = list(zip(deviations, powers))
        changed = True
        while changed:
            changed = False
            for j in range(1, len(simplified) - 1):
                (da, pa), (db, pb), (dc, pc) = simplified[j - 1 : j + 2]
                if db - da <= tolerance or dc - db <= tolerance:
                    continue
                if abs(pa + (pc - pa) * (db - da) / (dc - da) - pb) <= tolerance:
                    del simplified[j]
                    changed = True
                    break
        while (
            len(simplified) > 1
            and abs(simplified[0][1] - simplified[1][1]) <= tolerance
            and simplified[1][0] - simplified[0][0] > tolerance
        ):
            simplified.pop(0)
        while (
            len(simplified) > 1
            and abs(simplified[-1][1] - simplified[-2][1]) <= tolerance
            and simplified[-1][0] - simplified[-2][0] > tolerance
        ):
            simplified.pop()
        deviations = [float(d) for d, _ in simplified]
        powers = [float(pw) for _, pw in simplified]
        # No segment may run through a hole. Ranges with a cost of their own may touch, which leaves no hole.
        joined = ranges if own_costs is None else _join_ranges(ranges, tolerance)
        for (da, pa), (db, pb) in zip(simplified, simplified[1:]):
            if db - da <= tolerance:
                continue
            assert any(
                lo - tolerance <= min(pa, pb) and max(pa, pb) <= hi + tolerance
                for lo, hi in joined
            ), f"A response segment runs through a hole: {pa} to {pb} in {ranges}."
        return deviations, powers

    #: The keys a later device in a chain may have (see :meth:`_response_curve`): its ranges, plan and values of energy, the kinks of its groups, and its own cost per range (or None).
    CURVE_DOWNSTREAM_KEYS = frozenset(
        {"ranges", "p", "value_up", "value_down", "device_kinks", "own_costs"}
    )

    @staticmethod
    def _check_curve_costs(  # noqa: C901
        ranges, kinks, device_kinks, energy_value, downstream, own_costs=None
    ) -> None:
        """Raise a TypeError unless every cost :meth:`_response_curve` gets is one it knows to be convex and piecewise linear, with breakpoints it enumerates (see :meth:`_kink_deviations`).

        Those are kinks, as ``(position, slope)`` or ``(position, slope, side)`` with a side of -1, 0 or 1 (at the connection, or in the device's own power),
        a device's values of energy, as four numbers,
        its own cost per range, each a :class:`~flexmeasures.data.models.planning.curve_chain.ConvexPWL` on that range,
        and later devices in a chain, as dicts with only the keys in :attr:`CURVE_DOWNSTREAM_KEYS`, whose least costs are piecewise linear too (see :meth:`_downstream_costs`).
        A cost of any other form (a callable, a curve of another shape, a new key) needs its breakpoints enumerated before it is declared here.
        Only checked with :attr:`CHECK_CURVE_SEGMENTS`, as in the tests.
        """

        def is_number(value) -> bool:
            return isinstance(
                value, (int, float, np.integer, np.floating)
            ) and not isinstance(value, bool)

        def check_ranges(value, what: str):
            if not all(
                isinstance(r, (tuple, list))
                and len(r) == 2
                and all(is_number(x) for x in r)
                for r in value
            ):
                raise TypeError(f"{what} must be (min, max) pairs of numbers: {value}.")

        def check_kinks(value, what: str):
            for kink in value:
                if not (
                    isinstance(kink, (tuple, list))
                    and len(kink) in (2, 3)
                    and all(is_number(x) for x in kink)
                    and (len(kink) == 2 or kink[2] in (-1, 0, 1))
                ):
                    raise TypeError(
                        f"{what} must be kinks, as (position, slope) or (position, slope, side) with a side of -1, 0 or 1: {kink}."
                    )

        def check_own_costs(value, of_ranges, what: str):
            if value is not None and not (
                len(value) == len(of_ranges)
                and all(
                    isinstance(cost, ConvexPWL)
                    and (cost.xs[0], cost.xs[-1]) == (lo, hi)
                    for cost, (lo, hi) in zip(value, of_ranges)
                )
            ):
                raise TypeError(
                    f"{what} must be one convex piecewise-linear cost (ConvexPWL) per range, on that range: {value}."
                )

        check_ranges(ranges, "A device's ranges")
        check_own_costs(own_costs, ranges, "A device's own costs")
        check_kinks(kinks, "The connection's costs")
        check_kinks(device_kinks, "The costs on the device's groups")
        if energy_value is not None and not (
            isinstance(energy_value, (tuple, list))
            and len(energy_value) == 4
            and all(is_number(x) for x in energy_value)
        ):
            raise TypeError(
                f"A device's value of energy must be four numbers (slope_below, slope_above, value_up, value_down): {energy_value}."
            )
        for device in downstream:
            if not isinstance(device, dict):
                raise TypeError(
                    f"A later device in the chain must be a dict: {device}."
                )
            unknown = set(device) - StorageScheduler.CURVE_DOWNSTREAM_KEYS
            if unknown:
                raise TypeError(
                    f"A later device in the chain has costs the curve does not know to be piecewise linear: {sorted(unknown)}."
                )
            check_ranges(device["ranges"], "A later device's ranges")
            check_own_costs(
                device.get("own_costs"), device["ranges"], "A later device's own costs"
            )
            check_kinks(
                device.get("device_kinks", ()), "The costs on a later device's groups"
            )
            if not all(
                is_number(device[key]) for key in ("p", "value_up", "value_down")
            ):
                raise TypeError(
                    f"A later device's plan and values of energy must be numbers: {device}."
                )

    @staticmethod
    def _merge_close(values: list[float], tolerance: float) -> list[float]:
        """Sorted ``values`` without those within the tolerance of the one kept before them, keeping zero where it is among them.

        Dropping each stretch no longer than the tolerance instead would leave a gap wherever several such stretches follow each other,
        and the curve would bridge that gap with a sloped segment (through a hole between ranges, at a jump).
        """
        kept: list[float] = []
        for value in values:
            if kept and value - kept[-1] <= tolerance:
                if value == 0.0:
                    kept[-1] = value
                continue
            kept.append(value)
        return kept

    @staticmethod
    def _kink_deviations(
        positions: list[float], values: list[float], offset: float
    ) -> list[float]:
        """The deviations at which a power among ``values`` puts the connection on one of the ``positions``, and zero deviation, sorted.

        In :meth:`_response_curve`, these bound the stretches over which each range's best power and cost are linear in the deviation
        (the connection power is the deviation plus ``offset`` plus the device's power).
        """
        candidates = {0.0}
        for position in positions:
            for value in values:
                candidates.add(position - offset - value)
        return sorted(candidates)

    @staticmethod
    def _downstream_costs(
        downstream: list[dict],
        planned_connection_power: float,
        kinks: list[tuple[float, ...]],
        reference_price: float,
        tolerance: float,
    ) -> list:
        """The least cost the devices later in the chain can make of each connection power, per combination of their ranges (see :func:`chain_costs`).

        The connection's cost is measured from ``reference_price``, as in :meth:`_response_curve`, and so is each later device's own cost:
        moving ``u`` from its plan costs ``(reference_price - value_up) * u`` upwards and ``(reference_price - value_down) * u`` downwards,
        plus the commitments on groups it belongs to.
        A device with a cost of its own per range (see :meth:`_device_setpoint_costs`) has that cost instead of its values of energy.
        """
        from flexmeasures.data.models.planning.curve_chain import chain_costs, sample

        connection = sample(
            lambda z: StorageScheduler._connection_cost(
                z, planned_connection_power, kinks, tolerance
            ),
            [kink[0] for kink in kinks] + [planned_connection_power],
        )
        devices = []
        for device in downstream:
            p_j = device["p"]
            tilt_up = reference_price - device["value_up"]
            tilt_down = reference_price - device["value_down"]
            device_kinks = [
                kink
                for kink in device.get("device_kinks", ())
                if np.isfinite(kink[0]) and kink[1] > 0
            ]

            range_costs = device.get("own_costs")
            if range_costs is None:
                range_costs = [None] * len(device["ranges"])
            else:
                tilt_up = tilt_down = reference_price

            def own_cost(
                u, range_cost, p_j=p_j, up=tilt_up, down=tilt_down, dk=device_kinks
            ):
                cost = (
                    up * max(u, 0.0)
                    + down * min(u, 0.0)
                    + StorageScheduler._connection_cost(p_j + u, p_j, dk, tolerance)
                )
                if range_cost is not None:
                    # Right at the range's ends, a rounding error must not put the power outside it.
                    cost += range_cost(
                        min(max(p_j + u, range_cost.xs[0]), range_cost.xs[-1])
                    )
                return cost

            devices.append(
                [
                    sample(
                        functools.partial(own_cost, range_cost=range_cost),
                        [0.0]
                        + [kink[0] - p_j for kink in device_kinks]
                        + [x - p_j for x in (range_cost.xs if range_cost else ())],
                        lower=lo - p_j,
                        upper=hi - p_j,
                    )
                    for (lo, hi), range_cost in zip(device["ranges"], range_costs)
                ]
            )
        return chain_costs(connection, devices)

    def _kink_slopes(  # noqa: C901
        self,
        commodity_to_devices: dict[str, list[int]],
        site_capacities: dict[str, dict[str, np.ndarray]],
        price_kink: dict[str, np.ndarray],
        commitments: list,
        n: int,
        tolerance: float,
        planned_net: dict[str, np.ndarray] | None = None,
    ) -> dict[str, list[list[tuple[float, float]]]]:
        """Per commodity and slot, the connection's kinks as ``(position, slope)``, for the response curves (see :meth:`_response_curve`).

        Capacities, and commitments priced one way only, carry the side beyond which they cost (see :meth:`_connection_cost`);
        a device with a stock drops it, so a capacity at its plan costs both ways for it (see :meth:`_device_kinks_for`).
        The price kink adds the consumption price less the production price; a hard site capacity adds the sentinel slope :attr:`HARD_KINK_PRICE` (it has no price);
        a breach-priced one adds its breach price;
        a custom commitment on the commodity's whole connection (the flex-context's ``commitments``, not scoped to some devices) adds its up price less its down price at its baseline.
        Commitments on groups of devices are kinks in a device's own power (see :meth:`_group_kinks`).
        Given the planned connection power per commodity (``planned_net``), the window's peak breach ("any breach") adds a kink too (see :meth:`_peak_breach_kinks`).
        Kinks at the same position (within ``tolerance``) that cost on the same side are one kink (see :meth:`_merge_kinks`).
        """
        consumption_prices: dict[str, np.ndarray] = {}
        production_prices: dict[str, np.ndarray] = {}
        consumption_breach: dict[str, np.ndarray] = {}
        production_breach: dict[str, np.ndarray] = {}
        for c in commitments:
            name = getattr(c, "name", None)
            if not isinstance(name, str):
                continue
            if name.endswith(" net energy"):
                commodity = name[: -len(" net energy")]
                consumption_prices[commodity] = np.asarray(
                    c.upwards_deviation_price, dtype=float
                )[:n]
                production_prices[commodity] = np.asarray(
                    c.downwards_deviation_price, dtype=float
                )[:n]
            elif name.endswith(" all consumption breaches"):
                consumption_breach[name[: -len(" all consumption breaches")]] = (
                    np.asarray(c.upwards_deviation_price, dtype=float)[:n]
                )
            elif name.endswith(" all production breaches"):
                production_breach[name[: -len(" all production breaches")]] = (
                    -np.asarray(c.downwards_deviation_price, dtype=float)[:n]
                )
        slopes = {}
        for commodity in commodity_to_devices:
            caps = site_capacities.get(commodity, {})
            per_slot = []
            for t in range(n):
                kinks = []
                position = price_kink.get(commodity, np.full(n, np.nan))[t]
                if np.isfinite(position) and commodity in consumption_prices:
                    kinks.append(
                        (
                            float(position),
                            float(
                                max(
                                    consumption_prices[commodity][t]
                                    - production_prices[commodity][t],
                                    0.0,
                                )
                            ),
                        )
                    )
                # A capacity costs only beyond it (see :meth:`_connection_cost`): above a maximum, below a minimum.
                for key, side in (("hard max", 1), ("hard min", -1)):
                    if key in caps and np.isfinite(caps[key][t]):
                        kinks.append((float(caps[key][t]), self.HARD_KINK_PRICE, side))
                if (
                    "soft max" in caps
                    and np.isfinite(caps["soft max"][t])
                    and commodity in consumption_breach
                ):
                    kinks.append(
                        (
                            float(caps["soft max"][t]),
                            float(consumption_breach[commodity][t]),
                            1,
                        )
                    )
                if (
                    "soft min" in caps
                    and np.isfinite(caps["soft min"][t])
                    and commodity in production_breach
                ):
                    kinks.append(
                        (
                            float(caps["soft min"][t]),
                            float(production_breach[commodity][t]),
                            -1,
                        )
                    )
                kinks += self._custom_connection_kinks(commitments, commodity, t)
                per_slot.append(kinks)
            if planned_net is not None and commodity in planned_net:
                for t, kinks in enumerate(
                    self._peak_breach_kinks(
                        commitments, commodity, planned_net[commodity], n
                    )
                ):
                    per_slot[t] += kinks
            slopes[commodity] = [
                self._merge_kinks(kinks, tolerance) for kinks in per_slot
            ]
        return slopes

    @staticmethod
    def _merge_kinks(
        kinks: list[tuple[float, ...]], tolerance: float
    ) -> list[tuple[float, ...]]:
        """The kinks with those at the same position (within ``tolerance``) that cost on the same side merged into one, with the sum of their slopes, at the position of the first.

        Where no other slot breaches a breach-priced site capacity, the window's peak breach puts its kink at the capacity too (see :meth:`_peak_breach_kinks`),
        a rounding error apart (such as 0.007 and 0.007000000000000001 MW), which would give the curve two breakpoints where there is one.
        A kink without a side (or with side 0) costs both ways, so it merges only with another such kink.
        """
        merged: list[tuple[float, ...]] = []
        for kink in kinks:
            side = kink[2] if len(kink) > 2 else 0
            for j, other in enumerate(merged):
                other_side = other[2] if len(other) > 2 else 0
                if side == other_side and abs(kink[0] - other[0]) <= tolerance:
                    merged[j] = (other[0], other[1] + kink[1], *other[2:])
                    break
            else:
                merged.append(tuple(kink))
        return merged

    @staticmethod
    def _peak_breach_kinks(
        commitments: list, commodity: str, net: np.ndarray, n: int
    ) -> list[list[tuple[float, float, int]]]:
        """Per slot, the kinks of the commodity's peak breach commitments ("any breach"), as ``(position, slope, side)`` in connection power.

        A peak breach commitment prices the largest breach of a soft capacity within each group of slots once (named ``<commodity> any consumption breach`` or ``<commodity> any production breach``).
        Seen from one slot, with the other slots keeping their plans, its cost is its price times how far the slot's breach goes beyond the largest breach planned in the group's other slots (or beyond the capacity, if they breach nothing):
        a kink at the capacity moved out by that breach, costing only beyond it, with the peak breach price as slope.
        Where the slot itself sets the group's peak, alone, the kink lies between the plan and the capacity, so moving back towards it saves the peak price, until the other slots' peak.
        Breaches before the window, such as an earlier peak in a billing month, are not known here.
        """
        kinks: list[list[tuple[float, float, int]]] = [[] for _ in range(n)]
        for c in commitments:
            name = getattr(c, "name", None)
            for suffix, sign, price_attr in (
                (" any consumption breach", 1, "upwards_deviation_price"),
                (" any production breach", -1, "downwards_deviation_price"),
            ):
                if not (isinstance(name, str) and name == commodity + suffix):
                    continue
                capacity = np.asarray(c.quantity, dtype=float)[:n]
                slope = sign * np.asarray(getattr(c, price_attr), dtype=float)[:n]
                groups = (
                    np.asarray(c.group)[:n]
                    if getattr(c, "group", None) is not None
                    else np.zeros(n)
                )
                with np.errstate(invalid="ignore"):
                    breach = np.where(
                        np.isfinite(capacity),
                        np.maximum(sign * (net[:n] - capacity), 0.0),
                        0.0,
                    )
                for t in range(n):
                    if not (
                        np.isfinite(capacity[t])
                        and np.isfinite(slope[t])
                        and slope[t] > 0
                    ):
                        continue
                    others = (groups == groups[t]) & (np.arange(n) != t)
                    peak = float(np.max(breach[others])) if others.any() else 0.0
                    kinks[t].append(
                        (float(capacity[t] + sign * peak), float(slope[t]), sign)
                    )
        return kinks

    @staticmethod
    def _custom_connection_kinks(
        commitments: list, commodity: str, t: int
    ) -> list[tuple[float, float]]:
        """In slot ``t``, the kinks of the custom commitments on the commodity's whole connection: each at its baseline, with its up price less its down price as slope."""
        kinks = []
        for c in commitments:
            if not StorageScheduler._is_connection_commitment(c, commodity):
                continue
            if getattr(c, "provenance", None) != "custom":
                continue
            up = float(c.upwards_deviation_price.iloc[t])
            down = float(c.downwards_deviation_price.iloc[t])
            position = float(c.quantity.iloc[t])
            if up - down > 0 and np.isfinite(position):
                # A commitment priced one way only is a soft capacity: it costs only beyond its baseline.
                side = 1 if down == 0 else (-1 if up == 0 else 0)
                kinks.append((position, up - down, side))
        return kinks

    def _device_kinks_for(
        self, d: int, kinks: list[list[tuple[float, ...]]]
    ) -> list[list[tuple[float, ...]]]:
        """The connection's kinks as device ``d`` sees them: as given for a device without a stock, without their sides for one with a stock.

        Only used without :attr:`CURVE_DEVICE_VALUES`; with it, the device's own value of energy decides the sides (see :meth:`_device_energy_values`).

        The plan holds a device with a stock at a capacity because it values the energy beyond the price there, so moving back within the capacity costs it that value:
        for it, a capacity at the plan costs both ways, as the price kink does.
        A device without a stock, such as a PV panel, stores nothing for later, so curtailing it back within an import capacity gains nothing.
        """
        from flexmeasures.data.models.planning.devices import SOC_PARAM_FIELDS

        inventory = getattr(self, "device_inventory", None)
        has_stock = True
        if inventory is not None:
            try:
                model = inventory.by_index(d).flex_model or {}
            except IndexError:
                model = None
            if model is not None:
                # Every device gets a stock key, so whether it has a stock is whether its flex-model says anything about one.
                has_stock = model.get("state_of_charge") is not None or any(
                    field in model for field in SOC_PARAM_FIELDS
                )
        if not has_stock:
            return kinks
        return [[kink[:2] for kink in slot] for slot in kinks]

    def _has_stock(self, d: int) -> bool:
        """Whether device ``d`` has a stock: whether its flex-model says anything about one (every device gets a stock key)."""
        from flexmeasures.data.models.planning.devices import SOC_PARAM_FIELDS

        inventory = getattr(self, "device_inventory", None)
        if inventory is None:
            return True
        try:
            model = inventory.by_index(d).flex_model or {}
        except IndexError:
            return True
        return model.get("state_of_charge") is not None or any(
            field in model for field in SOC_PARAM_FIELDS
        )

    def _connection_slopes(
        self,
        commitments: list,
        commodity: str,
        caps: dict[str, np.ndarray],
        connection_power: np.ndarray,
        tolerance: float,
        peak_kinks: list[list[tuple[float, float, int]]] | None = None,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Per slot, the connection's marginal price just below and just above the given connection power (price per MW).

        It sums, over the commitments on the commodity's whole connection (each slot on its own: the energy prices, breach-priced capacities and custom commitments),
        the up price of those whose baseline lies below the power, and the down price of the others;
        a hard capacity right at the power adds :attr:`HARD_KINK_PRICE` beyond it.
        The window's peak breach is priced across slots, so it is given per slot as ``peak_kinks`` (see :meth:`_peak_breach_kinks`), with the other slots at their plans:
        each adds its slope beyond its position, so a slot at the window's peak breach pays the peak price for going further.
        """
        n = len(connection_power)
        below = np.zeros(n)
        above = np.zeros(n)
        for c in commitments:
            if not self._is_connection_commitment(c, commodity):
                continue
            quantity = np.asarray(c.quantity, dtype=float)[:n]
            up = np.nan_to_num(np.asarray(c.upwards_deviation_price, dtype=float)[:n])
            down = np.nan_to_num(
                np.asarray(c.downwards_deviation_price, dtype=float)[:n]
            )
            finite = np.isfinite(quantity)
            below += np.where(
                finite, np.where(connection_power > quantity + tolerance, up, down), 0
            )
            above += np.where(
                finite, np.where(connection_power >= quantity - tolerance, up, down), 0
            )
        with np.errstate(invalid="ignore"):
            if "hard max" in caps:
                above += np.where(
                    connection_power >= caps["hard max"][:n] - tolerance,
                    self.HARD_KINK_PRICE,
                    0,
                )
            if "hard min" in caps:
                below -= np.where(
                    connection_power <= caps["hard min"][:n] + tolerance,
                    self.HARD_KINK_PRICE,
                    0,
                )
        for t, kinks in enumerate((peak_kinks or [])[:n]):
            for position, slope, side in kinks:
                if side > 0:
                    # A consumption peak costs above its position: just above it, and just below too once the power is beyond it.
                    above[t] += (
                        slope if connection_power[t] >= position - tolerance else 0
                    )
                    below[t] += (
                        slope if connection_power[t] > position + tolerance else 0
                    )
                else:
                    # A production peak costs below its position: just below it, and just above too once the power is beyond it.
                    below[t] -= (
                        slope if connection_power[t] <= position + tolerance else 0
                    )
                    above[t] -= (
                        slope if connection_power[t] < position - tolerance else 0
                    )
        return below, above

    def _device_energy_values(  # noqa: C901
        self,
        d: int,
        ems_schedule: list[pd.Series],
        device_constraints: list[pd.DataFrame],
        initial_stock: list[float],
        slope_below: np.ndarray,
        slope_above: np.ndarray,
        tolerance: float,
        commitments: list = (),
        kinks: list[list[tuple[float, ...]]] | None = None,
        planned_connection_power: np.ndarray | None = None,
        group_kinks: list[list[tuple]] | None = None,
        group_low: np.ndarray | None = None,
        group_high: np.ndarray | None = None,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Per slot, device ``d``'s marginal value of energy: what it gains per MW it takes beyond its plan, and what it loses per MW it takes less (price per MW).

        A device without a stock (such as a PV panel) stores nothing for later, so its power is worth nothing to it either way, as in the plan's own costs.
        A device with a stock values energy by the best exchange the plan leaves it:
        a MW more in slot ``t`` is worth what taking less in another slot ``t'`` saves there (the connection's marginal price just below the plan in ``t'``),
        and a MW less costs what taking more in another slot costs there (the marginal price just above it),
        each scaled by the device's efficiencies, and only where the device has room to move that way in ``t'``
        and its stock (with its group's other devices at their plans) stays within its limits between ``t`` and ``t'``, soft limits counted as hard ones.
        The groups the device belongs to (such as a feeder) limit that room in ``t'``, too, with their other devices at their plans (see :meth:`_exchange_room_in_groups`):
        a battery cannot make up for energy in a slot where its feeder is full already.
        Keeping the energy to the end of the horizon (or doing without it) is worth what the plan's commitments on the stock at the end say (see :meth:`_value_stocks_at_end`), which count as soft limits.
        Where no exchange is open, the device cannot use (or miss) the energy at any price, which counts as :attr:`HARD_KINK_PRICE`.
        Finally, each value is capped by the connection's own marginal price in slot ``t``, so that the plan stays the device's best choice where nothing deviates.
        Where the device can only move by a jump to another operation mode, that cap is what the jump costs at the connection per MW, given the connection's ``kinks`` and its planned power
        (see :meth:`_price_of_jump`): past a site capacity, the plan could not choose that mode, however much it values the energy.

        These are the device's marginal values with the other devices at their plans (a one-device exchange):
        where the plan holds a device strictly within its bounds, the value equals the connection's marginal price, as the plan traded them against each other;
        where it holds it at one of its own bounds, the value may lie anywhere beyond, and only an exchange tells.
        Not yet counted: soft stock limits as breach-priced exchanges, the storage's losses over time, commitments on groups that are priced both ways, and exchanges through other devices.
        """
        n = len(ems_schedule[d])
        p = ems_schedule[d].to_numpy(dtype=float)
        hard = self.HARD_KINK_PRICE
        if not self._has_stock(d):
            zero = np.zeros(n)
            return np.minimum(zero, slope_above), np.maximum(zero, slope_below)

        dc = device_constraints[d]
        # The device's own power ranges, without the stock's reachability (an exchange keeps the stock at the end).
        lo, hi = self._own_power_bounds(dc)
        modes = dc.attrs.get("operation_modes")
        can_up = np.zeros(n, dtype=bool)
        can_down = np.zeros(n, dtype=bool)
        own_lo = p.copy()
        own_hi = p.copy()
        cap_up = np.array(slope_above, dtype=float)
        cap_down = np.array(slope_below, dtype=float)
        for t in range(n):
            ranges = self._response_band(
                float(p[t]),
                float(lo[t]),
                float(hi[t]),
                modes,
                set(REACTION_DIRECTIONS),
                tolerance,
            )
            own = next(
                (r for r in ranges if r[0] - tolerance <= p[t] <= r[1] + tolerance),
                (p[t], p[t]),
            )
            can_up[t] = own[1] > p[t] + tolerance
            can_down[t] = own[0] < p[t] - tolerance
            own_lo[t], own_hi[t] = own
            if kinks is None or planned_connection_power is None:
                continue
            offset = float(planned_connection_power[t]) - p[t]
            next_up = min((r[0] for r in ranges if r[0] > own[1]), default=None)
            if next_up is not None and not can_up[t]:
                cap_up[t] = self._price_of_jump(
                    p[t], next_up, cap_up[t], kinks[t], offset, tolerance
                )
            next_down = max((r[1] for r in ranges if r[1] < own[0]), default=None)
            if next_down is not None and not can_down[t]:
                cap_down[t] = self._price_of_jump(
                    p[t], next_down, cap_down[t], kinks[t], offset, tolerance
                )

        # What the device's groups leave of its room to make up for energy in each slot, and what doing so costs on their breach-priced limits.
        # The limits of its groups in the slot it reacts in are not in its value: its curve counts those, or the client keeps them (see :meth:`_group_limits`).
        exchange_below = np.array(slope_below, dtype=float)
        exchange_above = np.array(slope_above, dtype=float)
        if group_kinks is not None:
            own_lo, own_hi, price_below, price_above = self._exchange_room_in_groups(
                p, own_lo, own_hi, group_kinks, group_low, group_high, tolerance
            )
            can_up = own_hi > p + tolerance
            can_down = own_lo < p - tolerance
            exchange_below += price_below
            exchange_above += price_above

        # Stock per MW of extra (or less) power: the charging efficiency where it charges, the inverse discharging efficiency where it discharges.
        eta_up = dc["derivative up efficiency"].astype(float).fillna(1).to_numpy()
        eta_down = dc["derivative down efficiency"].astype(float).fillna(1).to_numpy()
        rate_up = np.where(p < -tolerance, 1 / eta_down, eta_up)
        rate_down = np.where(p > tolerance, eta_up, 1 / eta_down)

        # The planned stock of the device's stock group, its hard limits, and its soft ones (breach-priced stock commitments).
        group_devices = [d]
        for devices in (self.stock_groups or {}).values():
            if d in devices:
                group_devices = list(devices)
                break
        d0 = group_devices[0]
        dcg = device_constraints[d0]
        smax = dcg["max"].astype(float).to_numpy()
        smin = dcg["min"].astype(float).to_numpy()
        seq = dcg["equals"].astype(float).to_numpy()
        b_max = np.where(np.isnan(seq), np.where(np.isnan(smax), np.inf, smax), seq)
        b_min = np.where(np.isnan(seq), np.where(np.isnan(smin), -np.inf, smin), seq)
        changes = np.zeros(n)
        for k in group_devices:
            changes += (
                device_constraints[k]["stock delta"].astype(float).fillna(0).to_numpy()
            )
            changes += self._flow_to_stock_change(
                ems_schedule[k].to_numpy(dtype=float),
                device_constraints[k]["derivative up efficiency"]
                .astype(float)
                .fillna(1)
                .to_numpy(),
                device_constraints[k]["derivative down efficiency"]
                .astype(float)
                .fillna(1)
                .to_numpy(),
            )
        stock = np.cumsum(
            changes
        )  # at the end of each slot, relative to the initial stock, as the limits are
        stock_tolerance = max(tolerance, 1e-9)
        room_above = stock < b_max - stock_tolerance
        room_below = stock > b_min + stock_tolerance
        # Per slot, what a unit more stock saves, and a unit less costs, on the soft limits (stock commitments priced per slot):
        # below a soft minimum, more stock saves its breach price; at or above a soft maximum, more costs its breach price.
        gain_higher = np.zeros(n)
        cost_lower = np.zeros(n)
        soft_limits = (
            []
        )  # (quantity, up price, down price) per soft stock commitment, for the piecewise values
        for c in commitments:
            if (
                not isinstance(c, StockCommitment)
                or getattr(c, "_type", "each") != "each"
            ):
                continue
            devices = c.device if isinstance(c.device, pd.Series) else [c.device]
            if not any(dev in group_devices for dev in np.atleast_1d(devices)):
                continue
            quantity = np.asarray(c.quantity, dtype=float)[:n]
            up = np.nan_to_num(np.asarray(c.upwards_deviation_price, dtype=float)[:n])
            down = np.nan_to_num(
                np.asarray(c.downwards_deviation_price, dtype=float)[:n]
            )
            finite = np.isfinite(quantity)
            # The commitment's cost slope just above and just below the planned stock.
            right = np.where(stock >= quantity - stock_tolerance, up, down)
            left = np.where(stock > quantity + stock_tolerance, up, down)
            gain_higher -= np.where(finite, right, 0)
            cost_lower -= np.where(finite, left, 0)
            soft_limits.append((np.where(finite, quantity, np.nan), up, down))

        # Kept for the device's piecewise values (see :meth:`_device_energy_value_kinks`).
        self._exchange_inputs = getattr(self, "_exchange_inputs", {})
        self._exchange_inputs[d] = dict(
            p=p,
            own_lo=own_lo,
            own_hi=own_hi,
            reach_lo=lo,
            reach_hi=hi,
            rate_up=rate_up,
            rate_down=rate_down,
            room_above=np.where(np.isfinite(b_max), b_max - stock, np.inf),
            room_below=np.where(np.isfinite(b_min), stock - b_min, np.inf),
            gain_higher=gain_higher,
            cost_lower=cost_lower,
            stock=stock,
            soft_limits=soft_limits,
            stock_tolerance=stock_tolerance,
            slope_below=exchange_below,
            slope_above=exchange_above,
            cap_up=cap_up,
            cap_down=cap_down,
        )
        value_up = np.full(n, -hard)
        value_down = np.full(n, hard)
        for t in range(n):
            # Later slots: more now keeps the stock higher from t until t' (exclusive), less now keeps it lower.
            higher_ok = lower_ok = True
            higher_gain = lower_cost = 0.0
            for t2 in range(t + 1, n):
                higher_ok = higher_ok and room_above[t2 - 1]
                lower_ok = lower_ok and room_below[t2 - 1]
                higher_gain += gain_higher[t2 - 1]
                lower_cost += cost_lower[t2 - 1]
                if not (higher_ok or lower_ok):
                    break
                if higher_ok and can_down[t2]:
                    value_up[t] = max(
                        value_up[t],
                        (exchange_below[t2] / rate_down[t2] + higher_gain) * rate_up[t],
                    )
                if lower_ok and can_up[t2]:
                    value_down[t] = min(
                        value_down[t],
                        (exchange_above[t2] / rate_up[t2] + lower_cost) * rate_down[t],
                    )
            else:
                # Keeping the energy to the end of the horizon, or doing without it, is worth what it does on the soft limits on the way,
                # which include the value of the stock at the end.
                if higher_ok and room_above[n - 1]:
                    value_up[t] = max(
                        value_up[t], (higher_gain + gain_higher[n - 1]) * rate_up[t]
                    )
                if lower_ok and room_below[n - 1]:
                    value_down[t] = min(
                        value_down[t], (lower_cost + cost_lower[n - 1]) * rate_down[t]
                    )
            # Earlier slots: less in t' and more now keeps the stock lower from t' until t (exclusive), and the other way round.
            higher_ok = lower_ok = True
            higher_cost = lower_gain = 0.0
            for t2 in range(t - 1, -1, -1):
                lower_ok = lower_ok and room_below[t2]
                higher_ok = higher_ok and room_above[t2]
                # Less stock between t' and t costs on the soft limits, more saves.
                higher_cost += cost_lower[t2]
                lower_gain += gain_higher[t2]
                if not (higher_ok or lower_ok):
                    break
                if lower_ok and can_down[t2]:
                    value_up[t] = max(
                        value_up[t],
                        (exchange_below[t2] / rate_down[t2] - higher_cost) * rate_up[t],
                    )
                if higher_ok and can_up[t2]:
                    value_down[t] = min(
                        value_down[t],
                        (exchange_above[t2] / rate_up[t2] - lower_gain) * rate_down[t],
                    )
        # The plan is the device's best choice where nothing deviates: no more is worth more than it costs, no less saves more than it is worth.
        value_up = np.minimum(value_up, cap_up)
        value_down = np.maximum(value_down, cap_down)
        return value_up, value_down

    @staticmethod
    def _exchange_room_in_groups(
        p: np.ndarray,
        low: np.ndarray,
        high: np.ndarray,
        group_kinks: list[list[tuple]],
        group_low: np.ndarray,
        group_high: np.ndarray,
        tolerance: float,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """Per slot, the powers a device can move to there to make up for energy it takes (or leaves) in another slot, given the limits of its groups, and what those limits add to the price of doing so.

        A group's hard capacity bounds the device's power.
        A breach-priced one (or the device's own) counts as a hard one where the plan still keeps within it;
        where the plan sits at it, or crosses it, moving further costs its breach price, and moving back from beyond it saves that price.
        Commitments that are priced both ways are left out.

        :param p:           The device's planned power per slot (MW).
        :param low:         The lowest power the device itself can move to per slot (MW).
        :param high:        The highest power the device itself can move to per slot (MW).
        :param group_kinks: Per slot, the kinks of the commitments on the device's groups, in its own power, as given by :meth:`_group_kinks`.
        :param group_low:   The lowest power the groups' hard capacities leave the device per slot (MW).
        :param group_high:  The highest power the groups' hard capacities leave the device per slot (MW).
        :returns:           The lowest and highest power, and what a MW less saves and a MW more costs next to the plan (price per MW), per slot.
        """
        low = np.maximum(low, group_low)
        high = np.minimum(high, group_high)
        price_below = np.zeros(len(p))
        price_above = np.zeros(len(p))
        for t, slot in enumerate(group_kinks):
            for position, slope, _, side in slot:
                if side > 0:
                    if position > p[t] + tolerance:
                        high[t] = min(high[t], position)
                    else:
                        price_above[t] += slope
                        if position < p[t] - tolerance:
                            price_below[t] += slope
                elif side < 0:
                    if position < p[t] - tolerance:
                        low[t] = max(low[t], position)
                    else:
                        price_below[t] -= slope
                        if position > p[t] + tolerance:
                            price_above[t] -= slope
        # The plan itself is always within the room, whatever the solver's tolerance made of it.
        return np.minimum(low, p), np.maximum(high, p), price_below, price_above

    @staticmethod
    def _price_of_jump(
        p: float,
        power: float,
        slope: float,
        kinks: list[tuple[float, ...]],
        offset: float,
        tolerance: float,
    ) -> float:
        """What a device's jump from its plan ``p`` to ``power`` costs at the connection where nothing deviates, per MW.

        :param slope:  The connection's marginal price next to the plan, on the side of the jump (see :meth:`_connection_slopes`).
        :param kinks:  The connection's kinks, in connection power (see :meth:`_kink_slopes`).
        :param offset: The planned connection power less the device's plan (MW).
        """
        side = 1 if power > p else -1
        distance = side * (power - p)
        for position, kink_slope, *_ in kinks:
            # A kink at the plan is in the marginal price already.
            start = side * (position - offset - p)
            if np.isfinite(start) and tolerance < start < distance:
                slope += side * kink_slope * (distance - start) / distance
        return float(slope)

    def _device_setpoint_costs(  # noqa: C901
        self,
        d: int,
        ems_schedule: list[pd.Series],
        device_constraints: list[pd.DataFrame],
        initial_stock: list[float],
        slope_below: np.ndarray,
        slope_above: np.ndarray,
        kinks: list[list[tuple[float, ...]]],
        planned_connection_power: np.ndarray,
        device_kinks: list[list[tuple[float, ...]]],
        ranges: list[list[tuple[float, float]]],
        tolerance: float,
        commitments: list = (),
        group_low: np.ndarray | None = None,
        group_high: np.ndarray | None = None,
    ) -> list[list[ConvexPWL]] | None:
        """Per slot, what each setpoint costs device ``d`` itself, relative to its plan, if its operation modes convert at efficiencies of their own (else None).

        This is what :meth:`_device_energy_values` is to a device that converts at one efficiency per time step.
        For a device whose modes convert differently, a MW more has no single value:
        a jump to another mode changes the stock by the difference between what both modes yield,
        and to make up for it, other slots may have to run in another mode than planned, too.
        So a setpoint costs what re-planning all later slots costs at least (or saves at most, as a negative cost), over every mode they can run in,
        each at what it really converts at in that slot, with the stock (and its group's other devices at their plans) within its hard limits throughout (see :func:`costs_of_later_slots`).
        Earlier slots count as run by the plan: when the device reacts, they are past, so nothing can be made up for there.
        Where several modes hold a setpoint, the one that is best for the device counts, as in the plan.

        In those later slots, a power costs what the connection's commitments and those on the device's groups make of it, with the other devices at their plans;
        a hard site capacity limits it, as do the hard capacities of the device's groups, and soft stock limits count at their breach price from where they are crossed.
        Storage losses count too, and the stock left at the end of the horizon is worth what it is in the plan (see :meth:`_value_stocks_at_end`).

        No setpoint saves the device more than it costs at the connection where nothing deviates, so that the plan stays its best choice there.
        That does not hold for setpoints past a hard site capacity, which the plan could not choose.

        :param slope_below: Per slot, the connection's marginal price just below the plan (see :meth:`_connection_slopes`).
        :param slope_above: Per slot, the connection's marginal price just above the plan.
        :param kinks:       Per slot, the connection's kinks, in connection power (see :meth:`_kink_slopes`).
        :param planned_connection_power: Per slot, the planned connection power (MW).
        :param device_kinks: Per slot, the kinks of the commitments on the device's groups, in its own power (see :meth:`_group_kinks`).
        :param ranges:      Per slot, the ranges the device may move within (see :meth:`_device_band_ranges`).
        :param group_low:   The lowest power the groups' hard capacities leave the device per slot (MW), which limits what later slots can make up for.
                            In the slot it reacts in, the client keeps them (see :meth:`_group_limits`).
        :param group_high:  The highest power the groups' hard capacities leave the device per slot (MW).
        :returns:           Per slot, the cost as convex pieces, each on a range of its own; ranges may touch, and a power in none of them cannot be made up for.
        """
        dc = device_constraints[d]
        bands = self._bands_with_own_efficiency(dc)
        if not bands or not self._has_stock(d):
            return None
        n = len(ems_schedule[d])
        p = ems_schedule[d].to_numpy(dtype=float)
        lo, hi = self._own_power_bounds(dc)
        # The plan itself is always within the room its groups leave, whatever the solver's tolerance made of it.
        group_low = (
            np.full(n, -np.inf) if group_low is None else np.minimum(group_low, p)
        )
        group_high = (
            np.full(n, np.inf) if group_high is None else np.maximum(group_high, p)
        )

        # The stock of the device's stock group (absolute), with its limits, losses and changes by anything but this device.
        group_devices = [d]
        for devices in (self.stock_groups or {}).values():
            if d in devices:
                group_devices = list(devices)
                break
        d0 = group_devices[0]
        dcg = device_constraints[d0]
        initial = float(initial_stock[d0])
        kept = dcg["efficiency"].astype(float).fillna(1).to_numpy()
        # A stock that loses everything within a slot is left next to nothing, so that the stock before the slot can be told from the one after it.
        kept = np.maximum(kept, 1e-9)
        with np.errstate(divide="ignore", invalid="ignore"):
            counted = np.where(kept == 1, 1.0, (kept - 1) / np.log(kept))

        def planned_changes(k: int) -> np.ndarray:
            # The efficiencies are those of the planned modes (see :meth:`_apply_planned_mode_efficiencies`).
            etas = (
                device_constraints[k][column].astype(float).fillna(1).to_numpy()
                for column in ("derivative up efficiency", "derivative down efficiency")
            )
            return self._flow_to_stock_change(
                ems_schedule[k].to_numpy(dtype=float), *etas
            )

        others = np.zeros(n)
        for k in group_devices:
            others += (
                device_constraints[k]["stock delta"].astype(float).fillna(0).to_numpy()
            )
            if k != d:
                others += planned_changes(k)
        own_changes = planned_changes(d)
        stock = np.empty(n)
        level = initial
        for t in range(n):
            level = kept[t] * level + counted[t] * (own_changes[t] + others[t])
            stock[t] = level
        smax = dcg["max"].astype(float).to_numpy()
        smin = dcg["min"].astype(float).to_numpy()
        seq = dcg["equals"].astype(float).to_numpy()
        b_max = np.where(np.isnan(seq), np.where(np.isnan(smax), np.inf, smax), seq)
        b_min = np.where(np.isnan(seq), np.where(np.isnan(smin), -np.inf, smin), seq)
        # A limit is met within the solver's tolerance, but no more than that:
        # with holes between the modes, a new schedule might need a whole mode to make up for the least bit missing.
        high = np.maximum(initial + b_max, stock) + STOCK_TOLERANCE
        low = np.minimum(initial + b_min, stock) - STOCK_TOLERANCE

        soft_limits: list[list[tuple[float, float, float]]] = [[] for _ in range(n)]
        for c in commitments:
            if (
                not isinstance(c, StockCommitment)
                or getattr(c, "_type", "each") != "each"
            ):
                continue
            devices = c.device if isinstance(c.device, pd.Series) else [c.device]
            if not any(dev in group_devices for dev in np.atleast_1d(devices)):
                continue
            quantity = np.asarray(c.quantity, dtype=float)[:n]
            up = np.nan_to_num(np.asarray(c.upwards_deviation_price, dtype=float)[:n])
            down = np.nan_to_num(
                np.asarray(c.downwards_deviation_price, dtype=float)[:n]
            )
            for t in np.flatnonzero(np.isfinite(quantity)):
                soft_limits[t].append(
                    (initial + float(quantity[t]), float(up[t]), float(down[t]))
                )

        def soft_cost(stocks: np.ndarray, limits: list) -> np.ndarray:
            return sum(
                up * np.maximum(stocks - quantity, 0)
                + down * np.minimum(stocks - quantity, 0)
                for quantity, up, down in limits
            )

        # Per slot, what a power costs at the connection (and on the device's groups), relative to the plan, where it bends, and the powers a hard site capacity allows.
        def connection_costs(t: int):
            offset = planned_connection_power[t] - p[t]
            own_kinks = [kink for kink in device_kinks[t] if np.isfinite(kink[0])]
            above, below = float(slope_above[t]), float(slope_below[t])
            limit_low = p[t] if below <= -0.5 * self.HARD_KINK_PRICE else -np.inf
            limit_high = p[t] if above >= 0.5 * self.HARD_KINK_PRICE else np.inf
            further = []
            for position, slope, *_ in kinks[t]:
                position = position - offset
                if not np.isfinite(position) or abs(position - p[t]) <= tolerance:
                    continue  # a kink at the plan is in the marginal prices already
                if slope >= self.HARD_KINK_PRICE:
                    if position > p[t]:
                        limit_high = min(limit_high, position)
                    else:
                        limit_low = max(limit_low, position)
                else:
                    further.append((position, slope))

            def cost(power: np.ndarray) -> np.ndarray:
                power = np.asarray(power, dtype=float)
                total = np.where(power > p[t], above, below) * (power - p[t])
                for position, slope in further:
                    side = 1 if position > p[t] else -1
                    total = total + slope * np.maximum(side * (power - position), 0)
                if own_kinks:
                    total = total + np.array(
                        [
                            self._connection_cost(x, p[t], own_kinks, tolerance)
                            for x in power
                        ]
                    )
                return total

            bends = [float(p[t])] + [kink[0] for kink in further + own_kinks]
            return cost, bends, limit_low, limit_high

        def mode_stretches(t: int, limit_low: float, limit_high: float):
            """The powers each mode can run at, consumption and production apart, each with the stock change per MW."""
            for band in bands:
                least = max(band.min, lo[t], limit_low)
                most = min(band.max, hi[t], limit_high)
                if least > most + tolerance:
                    continue
                least = min(least, most)
                if most > 0 or least == most == 0:
                    yield max(least, 0.0), most, float(band.up_efficiency[t])
                if least < 0:
                    yield least, min(most, 0.0), 1 / float(band.down_efficiency[t])

        options: list[list[ModeOption]] = []
        costs_at_connection = []
        # Per slot, the stock changes a reaction can make there: a deviation may leave room for more than a hard site capacity allows in the plan.
        reach = []
        for t in range(n):
            changes = [own_changes[t]]
            for least, most, rate in mode_stretches(t, -np.inf, np.inf):
                changes += [rate * least, rate * most]
            reach.append((min(changes), max(changes)))
            cost, bends, limit_low, limit_high = connection_costs(t)
            costs_at_connection.append((cost, np.array(bends), limit_low, limit_high))
            # The plan itself is always an option, whatever the solver's tolerance made of it.
            slot = [ModeOption(own_changes[t], own_changes[t], 0.0, 0.0)]
            for least, most, rate in mode_stretches(
                t, max(limit_low, group_low[t]), min(limit_high, group_high[t])
            ):
                powers = np.unique(
                    [least, *(b for b in bends if least < b < most), most]
                )
                power_costs = cost(powers)
                if len(powers) == 1:
                    change = rate * least
                    slot.append(
                        ModeOption(change, change, power_costs[0], power_costs[0])
                    )
                for a in range(len(powers) - 1):
                    slot.append(
                        ModeOption(
                            rate * powers[a],
                            rate * powers[a + 1],
                            power_costs[a],
                            power_costs[a + 1],
                        )
                    )
            options.append(slot)

        later_costs = costs_of_later_slots(
            options,
            initial,
            low,
            high,
            kept,
            others,
            counted,
            [
                (
                    (
                        functools.partial(soft_cost, limits=limits),
                        np.array([limit[0] for limit in limits]),
                    )
                    if limits
                    else None
                )
                for limits in soft_limits
            ],
            reach,
        )

        # Differences this small are left out of the curves, as they only add breakpoints.
        slack = 100 * COST_SLACK * cost_scale(options)
        costs_per_slot = []
        for t in range(n):
            # What the later slots cost, by the stock change in this slot.
            stock_before = kept[t] * (stock[t - 1] if t else initial)
            cost_of_change = later_costs[t].rescaled(
                counted[t], stock_before + counted[t] * others[t]
            )
            planned_cost = float(cost_of_change(own_changes[t : t + 1])[0])
            by_mode = [StockCost.point(p[t], planned_cost)]
            for least, most, rate in mode_stretches(t, -np.inf, np.inf):
                # The same by the power, rather than by the stock change, for the powers of one mode.
                if rate > 0:
                    cost = cost_of_change.rescaled(rate, 0.0)
                else:
                    cost = StockCost.flat(least, most).plus_constant(
                        float(cost_of_change(np.zeros(1))[0])
                    )
                by_mode += [
                    cost.restricted(max(least, range_lo), min(most, range_hi))
                    for range_lo, range_hi in ranges[t]
                    if max(least, range_lo) <= min(most, range_hi) + STOCK_NOISE
                ]
            total = least_cost(by_mode)
            relative = total.plus_constant(-float(total(p[t : t + 1])[0]))
            cost, bends, limit_low, limit_high = costs_at_connection[t]

            def most_saved(power: np.ndarray) -> np.ndarray:
                # Past a hard site capacity, the plan had no choice, so a setpoint there may save any amount once a deviation leaves room for it.
                past = np.maximum(limit_low - power, 0) + np.maximum(
                    power - limit_high, 0
                )
                return cost(power) + self.HARD_KINK_PRICE * past

            limits = [x for x in (limit_low, limit_high) if np.isfinite(x)]
            relative = relative.raised_to(
                lambda power: -most_saved(power),
                np.unique(np.concatenate([bends, limits])),
            )
            costs_per_slot.append(convex_pieces(relative, tolerance, slack))
        return costs_per_slot

    def _device_energy_value_kinks(  # noqa: C901
        self, d: int, tolerance: float
    ) -> list[list[tuple[float, float]]]:
        """Per slot, where device ``d``'s value of energy drops as it moves further from its plan, as kinks in its own power ``(position, slope)``.

        The value of the first MW is the best exchange the plan leaves it (see :meth:`_device_energy_values`).
        But each exchange is open only so far: up to what the device can still move the other way in its other slot ``t'``,
        and up to what its stock can hold (or give) between ``t`` and ``t'`` (hard limits; soft limits are priced, not bounded).
        Exchanges are filled best first; the exchanges with later slots all keep the stock off its plan from ``t`` onwards, and those with earlier slots up to ``t``,
        so each family shares the stock's room on nested intervals, and filling best first is optimal.
        Where the exchanges in use run out, the value drops to the next one, which is a kink of the device's own cost at that power,
        with the drop in value as its slope (the same form as the kinks of the commitments on its groups, see :meth:`_group_kinks`).
        Beyond the last exchange, the device cannot use (or miss) the energy at any price, which counts as :attr:`HARD_KINK_PRICE`.
        A device without a stock values its power at nothing however much it moves, so it gets no kinks.

        Not yet counted: where a soft stock limit is crossed partway, its breach price applies from there; here it applies to the whole exchange or not at all.
        """
        inputs = getattr(self, "_exchange_inputs", {}).get(d)
        if inputs is None:
            return None
        p = inputs["p"]
        n = len(p)
        rate_up, rate_down = inputs["rate_up"], inputs["rate_down"]
        gain_higher, cost_lower = inputs["gain_higher"], inputs["cost_lower"]
        slope_below, slope_above = inputs["slope_below"], inputs["slope_above"]
        room_up_t2 = (
            inputs["own_hi"] - p
        )  # what the device can still take more in a slot
        room_down_t2 = p - inputs["own_lo"]  # what it can still take less
        # Per direction, the prices and rooms of the other slots, and the running sums of the soft limits' gains, so each slot's exchanges are a few array operations.
        slots = np.arange(n)
        other_price = {
            1: slope_below
            / rate_down,  # taking less in t' saves its marginal price below, per unit of stock
            -1: slope_above
            / rate_up,  # taking more in t' costs its marginal price above
        }
        other_room = {1: room_down_t2 * rate_down, -1: room_up_t2 * rate_up}
        later_gains = {
            1: np.concatenate([[0.0], np.cumsum(gain_higher)]),
            -1: np.concatenate([[0.0], np.cumsum(cost_lower)]),
        }
        earlier_gains = {
            1: np.concatenate([[0.0], np.cumsum(cost_lower)]),
            -1: np.concatenate([[0.0], np.cumsum(gain_higher)]),
        }

        def exchanges_for(direction: int):
            def build(t: int) -> list:
                """The exchanges open to moving ``direction`` in ``t``, best first: (value, what the other slot allows in MW at t, the stock interval, which stock room it uses).

                Moving up in t (more now) raises the stock from t until a later t', or lowers it from an earlier t' until t; moving down the other way round.
                """
                rate_t = rate_up[t] if direction == 1 else rate_down[t]
                later = slots[t + 1 :]
                later_gain = later_gains[direction][later] - later_gains[direction][t]
                earlier = slots[:t]
                earlier_gain = (
                    earlier_gains[direction][t] - earlier_gains[direction][earlier]
                )
                values = np.concatenate(
                    [
                        (other_price[direction][later] + later_gain) * rate_t,
                        (other_price[direction][earlier] - earlier_gain) * rate_t,
                        # Keeping the energy to the end of the horizon (or doing without it).
                        [
                            (later_gains[direction][n] - later_gains[direction][t])
                            * rate_t
                        ],
                    ]
                )
                caps = np.concatenate(
                    [
                        other_room[direction][later] / rate_t,
                        other_room[direction][earlier] / rate_t,
                        [np.inf],
                    ]
                )
                later_room = "above" if direction == 1 else "below"
                earlier_room = "below" if direction == 1 else "above"
                intervals = (
                    [(t, int(t2)) for t2 in later]
                    + [(int(t2), t) for t2 in earlier]
                    + [(t, n)]
                )
                rooms = (
                    [later_room] * len(later)
                    + [earlier_room] * len(earlier)
                    + [later_room]
                )
                # Best first: the highest value for taking more, the lowest loss for taking less.
                order = np.argsort(-values * direction, kind="stable")
                return [
                    (float(values[k]), float(caps[k]), intervals[k], rooms[k])
                    for k in order
                    if caps[k] > tolerance
                ]

            return build

        exchange_table = {1: exchanges_for(1), -1: exchanges_for(-1)}

        kinks_per_slot = []
        for t in range(n):
            kinks = []
            for direction in (1, -1):
                # The exchanges open to moving ``direction`` in t: (value, what the other slot allows in MW at t, the stock interval, which stock room it uses).
                # Moving up in t (more now) raises the stock from t until a later t', or lowers it from an earlier t' until t; moving down the other way round.
                rate_t = rate_up[t] if direction == 1 else rate_down[t]
                if inputs.get("soft_limits"):
                    steps = self._fill_exchanges_with_soft_limits(
                        inputs, t, direction, rate_t, tolerance
                    )
                else:
                    steps = self._fill_exchanges(
                        inputs,
                        t,
                        direction,
                        rate_t,
                        exchange_table[direction](t),
                        tolerance,
                    )
                # The plan is the device's best choice where nothing deviates (see :meth:`_device_energy_values`).
                # Only kinks within the device's reach matter: beyond its power limits it cannot move anyway.
                reach = (
                    inputs["reach_hi"][t] if direction == 1 else inputs["reach_lo"][t]
                )
                cap_value = (
                    inputs["cap_up"][t] if direction == 1 else inputs["cap_down"][t]
                )
                position = p[t]
                previous = None
                for width, value in steps:
                    value = (
                        min(value, cap_value)
                        if direction == 1
                        else max(value, cap_value)
                    )
                    if previous is not None and abs(value - previous) > 1e-12:
                        kinks.append((position, abs(previous - value)))
                    previous = value
                    position = position + direction * width
                    if (
                        not np.isfinite(position)
                        or direction * (position - reach) >= -tolerance
                    ):
                        break
            kinks_per_slot.append(kinks)
        return kinks_per_slot

    def _fill_exchanges(
        self,
        inputs: dict,
        t: int,
        direction: int,
        rate_t: float,
        exchanges: list,
        tolerance: float,
    ) -> list[tuple[float, float]]:
        """Fill the exchanges open to a device in slot ``t`` best first, as steps ``(width in MW at t, value)`` (see :meth:`_device_energy_value_kinks`).

        Each exchange keeps one value however far it goes, as no soft stock limit bends it.
        """
        p = inputs["p"]
        rooms = {
            "above": inputs["room_above"].astype(float).copy(),
            "below": inputs["room_below"].astype(float).copy(),
        }
        span = (
            inputs["reach_hi"][t] - p[t]
            if direction == 1
            else p[t] - inputs["reach_lo"][t]
        )
        steps: list[tuple[float, float]] = []
        filled = 0.0
        # The exchanges with later slots all move the stock in slot t, and those with earlier slots all in slot t - 1:
        # once the stock has no room left there, none of that family fits any more.
        blocked = set()
        for value, cap, (start, stop), room in exchanges:
            if filled >= span - tolerance:
                return steps
            family = (room, start == t)
            if family in blocked:
                continue
            common = t if start == t else t - 1
            if rooms[room][common] <= tolerance * rate_t:
                blocked.add(family)
                continue
            stock_room = rooms[room][start:stop]
            fits = float(np.min(stock_room)) / rate_t if len(stock_room) else np.inf
            width = min(cap, max(fits, 0.0))
            if width <= tolerance:
                continue
            if np.isfinite(width):
                rooms[room][start:stop] -= width * rate_t
            steps.append((width, value))
            filled += width
            if not np.isfinite(width):
                return steps
        steps.append((np.inf, -self.HARD_KINK_PRICE * direction))
        return steps

    def _fill_exchanges_with_soft_limits(  # noqa: C901
        self,
        inputs: dict,
        t: int,
        direction: int,
        rate_t: float,
        tolerance: float,
    ) -> list[tuple[float, float]]:
        """Fill the exchanges open to a device in slot ``t`` best first, as steps ``(width in MW at t, value)``, where soft stock limits bend their values.

        An exchange moves the stock off its plan on an interval of slots, and a soft stock limit on one of those slots
        prices the stock from where it is crossed on (its breach price), not for the whole exchange or not at all.
        So an exchange's value depends on how far the stock has moved already, on each slot of its interval:
        the exchanges are filled in small steps, each up to the next point where some value changes
        (an exchange's own room, the stock's room, or a soft limit crossed on some slot), always taking the best at that point.
        The soft limits' costs are convex in the stock, so values only worsen as the stock moves further, and best first stays optimal.
        """
        p = inputs["p"]
        n = len(p)
        hard = self.HARD_KINK_PRICE
        rate_up, rate_down = inputs["rate_up"], inputs["rate_down"]
        slope_below, slope_above = inputs["slope_below"], inputs["slope_above"]
        stock = inputs["stock"]
        stock_tolerance = inputs["stock_tolerance"]
        soft_limits = inputs["soft_limits"]
        room_up_t2 = inputs["own_hi"] - p
        room_down_t2 = p - inputs["own_lo"]
        # How far the stock has moved off its plan, per slot, upwards ("above") and downwards ("below").
        shift = {"above": np.zeros(n), "below": np.zeros(n)}
        rooms = {
            "above": inputs["room_above"].astype(float),
            "below": inputs["room_below"].astype(float),
        }

        def soft_slopes(room: str) -> tuple[np.ndarray, np.ndarray]:
            """Per slot, what moving the stock one unit further (up for "above", down for "below") gains, and how far it can move before that changes."""
            gain = np.zeros(n)
            reach = np.full(n, np.inf)
            for quantity, up, down in soft_limits:
                finite = np.isfinite(quantity)
                if room == "above":
                    level = stock + shift["above"]
                    beyond = level >= quantity - stock_tolerance
                    gain -= np.where(finite, np.where(beyond, up, down), 0)
                    distance = np.where(finite & ~beyond, quantity - level, np.inf)
                else:
                    level = stock - shift["below"]
                    beyond = level > quantity + stock_tolerance
                    # Moving the stock down costs the left slope, which counts as a negative gain for the "below" values (see :meth:`_device_energy_values`).
                    gain -= np.where(finite, np.where(beyond, up, down), 0)
                    distance = np.where(finite & beyond, level - quantity, np.inf)
                reach = np.minimum(
                    reach, np.where(distance > stock_tolerance, distance, np.inf)
                )
            return gain, reach

        # The exchanges, as arrays: with a later slot t' (the stock moves on t..t'-1), or an earlier one (on t'..t-1), and keeping it to the end (on t..n-1).
        later = np.arange(t + 1, n)
        earlier = np.arange(0, t)
        later_room = "above" if direction == 1 else "below"
        earlier_room = "below" if direction == 1 else "above"
        if direction == 1:
            other_price = slope_below / rate_down
            other_room = room_down_t2 * rate_down
        else:
            other_price = slope_above / rate_up
            other_room = room_up_t2 * rate_up
        base = (
            np.concatenate([other_price[later], other_price[earlier], [0.0]]) * rate_t
        )
        cap = np.concatenate(
            [other_room[later] / rate_t, other_room[earlier] / rate_t, [np.inf]]
        )
        is_later = np.concatenate(
            [np.ones(len(later), bool), np.zeros(len(earlier), bool), [True]]
        )
        # Each later interval starts at t and ends before ``end``; each earlier one starts at ``begin`` and ends at t - 1.
        end = np.concatenate([later, np.full(len(earlier), t), [n]])
        begin = np.concatenate([np.full(len(later), t), earlier, [t]])
        sign = np.where(is_later, 1.0, -1.0)

        def interval_sums(values: np.ndarray) -> np.ndarray:
            """Per exchange, the sum of ``values`` over its interval."""
            running = np.concatenate([[0.0], np.cumsum(values)])
            return running[end] - running[begin]

        def interval_minima(values: np.ndarray) -> np.ndarray:
            """Per exchange, the minimum of ``values`` over its interval (inf for an empty one): running minima from t onwards, and from t - 1 backwards."""
            forward = np.minimum.accumulate(values[t:]) if t < n else np.array([])
            backward = (
                np.minimum.accumulate(values[:t][::-1])[::-1] if t > 0 else np.array([])
            )
            result = np.full(len(base), np.inf)
            has_later = is_later & (end > t)
            result[has_later] = forward[end[has_later] - t - 1]
            result[~is_later] = backward[begin[~is_later]]
            return result

        span = (
            inputs["reach_hi"][t] - p[t]
            if direction == 1
            else p[t] - inputs["reach_lo"][t]
        )
        steps: list[tuple[float, float]] = []
        filled = 0.0
        # Each round exhausts an exchange, fills the stock somewhere, or crosses a soft limit somewhere, so this bounds the rounds.
        for _ in range(len(base) + 2 * n * (len(soft_limits) + 1) + 2):
            if filled >= span - tolerance:
                break
            values = np.empty(len(base))
            room_left = np.empty(len(base))
            soft_reach = np.empty(len(base))
            for room, family in ((later_room, is_later), (earlier_room, ~is_later)):
                gain, reach = soft_slopes(room)
                values[family] = (
                    base[family] + sign[family] * interval_sums(gain)[family] * rate_t
                )
                room_left[family] = interval_minima(rooms[room] - shift[room])[family]
                soft_reach[family] = interval_minima(reach)[family]
            open_ = (cap > tolerance) & (room_left > stock_tolerance)
            if not open_.any():
                steps.append((np.inf, -hard * direction))
                return steps
            candidates = np.flatnonzero(open_)
            e = candidates[np.argmax(direction * values[candidates])]
            value = float(values[e])
            width = min(cap[e], room_left[e] / rate_t, soft_reach[e] / rate_t)
            width = min(width, span - filled + tolerance)
            if not np.isfinite(width):
                steps.append((np.inf, value))
                return steps
            room = later_room if is_later[e] else earlier_room
            shift[room][begin[e] : end[e]] += width * rate_t
            cap[e] -= width
            if steps and abs(steps[-1][1] - value) <= 1e-12:
                steps[-1] = (steps[-1][0] + width, value)
            else:
                steps.append((width, value))
            filled += width
        return steps

    @staticmethod
    def _is_connection_commitment(c, commodity: str) -> bool:
        """Whether a flow commitment binds the commodity's whole connection, each slot on its own (not the window's peak)."""
        return (
            isinstance(c, FlowCommitment)
            and getattr(c, "_type", "each") == "each"
            and StorageScheduler._device_group_labels(c) == {commodity}
        )

    @staticmethod
    def _is_group_commitment(c) -> bool:
        """Whether a commitment is scoped to a group by the flex-model's ``group`` field, rather than binding a commodity's whole connection.

        A group may hold every device of its commodity (a feeder with all the site's devices behind it), so membership alone does not tell a group from the connection.
        """
        return any(
            str(label).startswith("group:")
            for label in StorageScheduler._device_group_labels(c)
        )

    def _member_sensor(self, k: int, sensors: list):
        """The power sensor of a group's member ``k``: a scheduled device's own, or the sensor an inflexible member's flex-model entry references."""
        if k < len(sensors):
            return sensors[k]
        device = self.device_inventory.by_index(k)
        if device.power_sensor is not None:
            return device.power_sensor
        reference = device.sensor_reference
        return reference.get("sensor") if isinstance(reference, dict) else reference

    def _shares_in_group(self, g: int) -> dict[int, float]:
        """Per device under EMS constraint ``g``, the share of its power that counts towards it."""
        shares = getattr(self, "ems_constraint_shares", None) or []
        shares_in_g = (shares[g] if g < len(shares) else None) or {}
        return {k: shares_in_g.get(k, 1.0) for k in self.ems_constraint_groups[g]}

    def _is_group_constraint(self, g: int) -> bool:
        """Whether EMS constraint ``g`` is a group's power capacity, rather than a commodity's whole connection: groups are labelled ``asset:<id>`` or ``sensor:<id>``."""
        labels = getattr(self, "ems_constraint_group_labels", None) or []
        return g < len(labels) and str(labels[g]).startswith(("asset:", "sensor:"))

    @staticmethod
    def _is_device_commitment(c) -> bool:
        """Whether a commitment is a device's own, such as its breach-priced consumption or production capacity, rather than one on a connection, a group or a scoped set of devices.

        Only a device's own commitments keep the default device groups (one per device, labelled by number);
        the others are labelled by their commodity, ``group:...`` or ``scoped-commitment-...`` (see :meth:`_device_group_labels`).
        """
        labels = StorageScheduler._device_group_labels(c)
        return bool(labels) and not any(isinstance(label, str) for label in labels)

    @staticmethod
    def _device_group_labels(c) -> set:
        """The labels of a commitment's device groups: the commodity for a commitment on a whole connection, ``group:...`` for a group, ``scoped-commitment-...`` for a scoped one."""
        if isinstance(c.device_group, pd.Series):
            return set(c.device_group.dropna().values)
        return {c.device_group}

    @staticmethod
    def _unlabeled_kink(kink: tuple) -> tuple:
        """A kink of :meth:`_group_kinks` without its group label, as ``(position, slope, side)``, or as given if it has no label (such as a kink of the device's own value of energy)."""
        if len(kink) > 3:
            return (kink[0], kink[1], kink[3])
        return tuple(kink[:2])

    def _group_kinks(
        self,
        d: int,
        ems_schedule: list[pd.Series],
        ems_constraints: list[pd.DataFrame],
        commitments: list,
        full_sets: list[set[int]],
        n: int,
        commodity_to_devices_keys=(),
    ) -> tuple[
        list[list[tuple[float, float, str | None, int]]], np.ndarray, np.ndarray
    ]:
        """Per slot, the kinks of the commitments on groups of devices that device ``d`` belongs to, in its own power, and the room the groups' hard capacities leave it.

        A group's flow moves only with the device itself (the other devices are taken to keep their plans), so a kink of the group's flow at ``q``
        lies at ``q - (planned group flow - p)`` in the device's power, with the commitment's up price less its down price as its slope:
        a soft intermediate constraint (a group's consumption or production capacity, at its breach price),
        or a custom commitment scoped to some devices (``sensors`` or ``group``).
        The device's own breach-priced consumption or production capacity counts as such a kink too (a group of the device alone), even where the device is alone on its connection.
        A group's hard power capacity bounds the device's power to what keeps the group's flow within it.
        Where only a share of the device's power counts towards the group, the device has to move by that much more to move the group's flow by the same amount:
        the kink lies at ``p + (q - planned group flow) / share`` instead, its slope is the prices' difference times the share, and the room under a hard capacity is divided by the share, too.
        Each kink comes as ``(position, slope, label, side)``, with the label of the commitment's group and the side beyond which it costs:
        a commitment priced one way only (such as a breach-priced capacity) costs only beyond it, also where the plan sits at it (see :meth:`_connection_cost`),
        as moving back within a capacity breaches nothing.

        :returns: The kinks per slot, and the lowest and highest power the hard group capacities leave the device per slot (MW, -inf and inf where none applies).
        """
        p = ems_schedule[d].to_numpy(dtype=float)

        def planned(devices, shares: dict[int, float]) -> np.ndarray:
            return sum(
                (
                    ems_schedule[k].to_numpy(dtype=float) * shares.get(k, 1.0)
                    for k in devices
                    if k < len(ems_schedule)
                ),
                np.zeros(n),
            )

        kinks: list[list[tuple[float, float, str | None, int]]] = [[] for _ in range(n)]
        for c in commitments:
            if (
                not isinstance(c, FlowCommitment)
                or getattr(c, "_type", "each") != "each"
            ):
                continue
            if self._device_group_labels(c) <= set(commodity_to_devices_keys):
                continue  # a commitment on a whole connection (see :meth:`_kink_slopes`)
            shares = c.device_share or {}
            share = shares.get(d, 1.0)
            for t in range(n):
                devices = c.device.iloc[t]
                devices = (
                    set(devices)
                    if isinstance(devices, (list, tuple, set))
                    else {devices}
                )
                # A commitment on every device of a commodity is one on its connection (see :meth:`_kink_slopes`),
                # except a device's own, such as its breach-priced consumption or production capacity, which binds the device even where it is alone on its connection.
                if d not in devices or (
                    not self._is_group_commitment(c)
                    and not shares
                    and not (devices == {d} and self._is_device_commitment(c))
                    and any(devices >= full for full in full_sets)
                ):
                    continue
                up = float(c.upwards_deviation_price.iloc[t])
                down = float(c.downwards_deviation_price.iloc[t])
                slope = (up - down) * share
                position = float(c.quantity.iloc[t])
                if slope > 0 and np.isfinite(position):
                    others = float(planned(devices, shares)[t]) - share * p[t]
                    label = next(iter(self._device_group_labels(c)), None)
                    # A commitment priced one way only is a soft capacity: it costs only beyond it (as on the connection, see :meth:`_custom_connection_kinks`).
                    side = 1 if down == 0 else (-1 if up == 0 else 0)
                    kinks[t].append(((position - others) / share, slope, label, side))

        low = np.full(n, -np.inf)
        high = np.full(n, np.inf)
        for g, group_devices in enumerate(self.ems_constraint_groups or []):
            group_devices = set(group_devices)
            if d not in group_devices or not self._is_group_constraint(g):
                continue
            shares = self._shares_in_group(g)
            share = shares[d]
            others = planned(group_devices, shares) - share * p
            cap_max = ems_constraints[g]["derivative max"].astype(float).to_numpy()
            cap_min = ems_constraints[g]["derivative min"].astype(float).to_numpy()
            high = np.fmin(
                high,
                np.where(np.isnan(cap_max), np.inf, (cap_max - others) / share),
            )
            low = np.fmax(
                low,
                np.where(np.isnan(cap_min), -np.inf, (cap_min - others) / share),
            )
        return kinks, low, high

    def _group_limits(
        self,
        d: int,
        sensors: list,
        ems_schedule: list[pd.Series],
        ems_constraints: list[pd.DataFrame],
        commitments: list,
        n: int,
    ) -> list[list[dict]]:
        """Per slot, the groups of devices that device ``d`` belongs to, each with its own reference and the range its flow may deviate within.

        Served next to the device's curve, so a client keeps each group within its limits as the devices react, whatever the group's other devices do:
        the reference is the group's planned flow, and the range runs from its lower to its upper limit, each less the reference (MW; infinite where there is none).
        The limits are the group's hard ``power-capacity`` and its breach-priced ``consumption-capacity`` and ``production-capacity``;
        a breach-priced limit the plan already crosses is no limit to react to, so it is left out on that side.
        The members are the sensors of the group's devices, so the client can tell which devices' moves count towards the group,
        and the shares, in the order of the members, say for how much: the reference and range are in the group's own flow, so a member has its room divided by its share.
        A device may belong to several groups that do not hold one another, such as the phases of a connection; each of them is a limit of its own to keep.
        """
        p_all = [s_.to_numpy(dtype=float) for s_ in ems_schedule]
        labels = getattr(self, "ems_constraint_group_labels", None) or []
        result: list[list[dict]] = [[] for _ in range(n)]
        for g, group_devices in enumerate(self.ems_constraint_groups or []):
            group_devices = set(group_devices)
            if d not in group_devices or not self._is_group_constraint(g):
                continue
            label = labels[g] if g < len(labels) else str(g)
            members = [k for k in sorted(group_devices) if k < len(p_all)]
            shares = self._shares_in_group(g)
            planned = sum((p_all[k] * shares[k] for k in members), np.zeros(n))
            cap_max = ems_constraints[g]["derivative max"].astype(float).to_numpy()
            cap_min = ems_constraints[g]["derivative min"].astype(float).to_numpy()
            high = np.where(np.isnan(cap_max), np.inf, cap_max)
            low = np.where(np.isnan(cap_min), -np.inf, cap_min)
            hard_high, hard_low = high.copy(), low.copy()
            for c in commitments:
                if (
                    not isinstance(c, FlowCommitment)
                    or getattr(c, "_type", "each") != "each"
                    or self._device_group_labels(c) != {f"group:{label}"}
                ):
                    continue
                position = c.quantity.to_numpy(dtype=float)
                up = c.upwards_deviation_price.to_numpy(dtype=float)
                down = c.downwards_deviation_price.to_numpy(dtype=float)
                for t in range(n):
                    if not np.isfinite(position[t]):
                        continue
                    if down[t] == 0 and up[t] > 0 and planned[t] <= position[t]:
                        high[t] = min(high[t], position[t])
                    elif up[t] == 0 and down[t] < 0 and planned[t] >= position[t]:
                        low[t] = max(low[t], position[t])
            for t in range(n):
                group = {
                    "group": label,
                    "members": [self._member_sensor(k, sensors) for k in members],
                    "shares": [shares[k] for k in members],
                    "reference": float(planned[t]),
                    "range": (
                        float(min(low[t] - planned[t], 0.0)),
                        float(max(high[t] - planned[t], 0.0)),
                    ),
                }
                if high[t] < hard_high[t] or low[t] > hard_low[t]:
                    # A breach-priced limit narrows the range: the hard range is served next to it,
                    # and a curve of how far the group pays to go past its breach-priced limit is added once all devices' curves are known (see :meth:`_group_curves`).
                    group["hard-range"] = (
                        float(min(hard_low[t] - planned[t], 0.0)),
                        float(max(hard_high[t] - planned[t], 0.0)),
                    )
                result[t].append(group)
        return result

    def _device_band_ranges(
        self,
        d: int,
        ems_schedule: list[pd.Series],
        device_constraints: list[pd.DataFrame],
        initial_stock: list[float],
        directions: set[str],
        tolerance: float,
    ) -> list[list[tuple[float, float]]]:
        """Per slot, all the ranges device ``d`` may move within.

        They start from the device's own bounds, cut to its reaction directions and split by its operation modes (see :meth:`_response_band`),
        and are narrowed so that the stock constraints stay reachable (see :meth:`_stock_reachability_band`).
        """
        p = ems_schedule[d].to_numpy(dtype=float)
        dc = device_constraints[d]

        # The device's own power bounds.
        lo, hi = self._own_power_bounds(dc)
        bands = self._bands_with_own_efficiency(dc)
        if bands:
            # The same stock change takes a different power in each operation mode, so each mode is narrowed by itself.
            y_min, y_max = self._reachable_stock_changes(
                d, ems_schedule, device_constraints, initial_stock, lo, hi
            )
            narrowed = []
            with np.errstate(divide="ignore", invalid="ignore"):
                for band in bands:
                    etas = np.array(band.up_efficiency), np.array(band.down_efficiency)
                    low = self._stock_change_to_flow(y_min, *etas)
                    high = self._stock_change_to_flow(y_max, *etas)
                    narrowed.append((np.fmax(band.min, low), np.fmin(band.max, high)))
            return [
                self._response_band(
                    float(p[t]),
                    float(lo[t]),
                    float(hi[t]),
                    [(float(low[t]), float(high[t])) for low, high in narrowed],
                    directions,
                    tolerance,
                )
                for t in range(len(p))
            ]
        # Stock reachability under a one-slot deviation, with the device's own bounds as its re-planning room.
        lo_s, hi_s = self._stock_reachability_band(
            d, ems_schedule, device_constraints, initial_stock, lo, hi
        )
        hi = np.fmax(np.fmin(hi, hi_s), p)
        lo = np.fmin(np.fmax(lo, lo_s), p)

        modes = dc.attrs.get("operation_modes")

        return [
            self._response_band(
                float(p[t]),
                float(lo[t]),
                float(hi[t]),
                modes,
                directions,
                tolerance,
            )
            for t in range(len(p))
        ]

    def _site_capacities(
        self,
        commodity_to_devices: dict[str, list[int]],
        ems_constraints: list[pd.DataFrame],
        commitments: list,
        num_devices: int,
        n: int,
    ) -> dict[str, dict[str, np.ndarray]]:
        """Per commodity and slot, the site capacities: hard ones from the EMS constraints, and soft (breach-priced) ones from the breach commitments.

        Each commodity maps to the arrays ``"hard max"``, ``"hard min"``, ``"soft max"`` and ``"soft min"`` (MW, consumption positive),
        NaN where there is no such capacity, or where breaching a soft one costs nothing.
        """
        # Per-commodity soft site capacities, as embedded in the breach commitments, NaN where breaching them costs nothing.
        soft_consumption_capacities = {}
        soft_production_capacities = {}
        for c in commitments:
            name = getattr(c, "name", None)
            if isinstance(name, str) and name.endswith(" all consumption breaches"):
                commodity = name[: -len(" all consumption breaches")]
                quantity = np.asarray(c.quantity, dtype=float)[:n]
                price = np.asarray(c.upwards_deviation_price, dtype=float)[:n]
                soft_consumption_capacities[commodity] = np.where(
                    price > 0, quantity, np.nan
                )
            elif isinstance(name, str) and name.endswith(" all production breaches"):
                commodity = name[: -len(" all production breaches")]
                quantity = np.asarray(c.quantity, dtype=float)[:n]
                price = np.asarray(c.downwards_deviation_price, dtype=float)[:n]
                soft_production_capacities[commodity] = np.where(
                    price < 0, quantity, np.nan
                )

        ems_constraint_groups = self.ems_constraint_groups or []
        capacities = {}
        for commodity, devices in commodity_to_devices.items():
            device_set = {k for k in devices if k < num_devices}
            hard_max = np.full(n, np.nan)
            hard_min = np.full(n, np.nan)
            for g, group_devices in enumerate(ems_constraint_groups):
                # The site capacity of a commodity constrains the group of all its devices.
                # A group that holds them all for a share of their power has another flow than the connection.
                if set(group_devices) != device_set or any(
                    share != 1 for share in self._shares_in_group(g).values()
                ):
                    continue
                hard_max = ems_constraints[g]["derivative max"].astype(float).to_numpy()
                hard_min = ems_constraints[g]["derivative min"].astype(float).to_numpy()
                break
            capacities[commodity] = {
                "hard max": hard_max,
                "hard min": hard_min,
                "soft max": soft_consumption_capacities.get(
                    commodity, np.full(n, np.nan)
                ),
                "soft min": soft_production_capacities.get(
                    commodity, np.full(n, np.nan)
                ),
            }
        return capacities

    def _intended_connection_power(
        self,
        commodity_to_devices: dict[str, list[int]],
        ems_schedule: list[pd.Series],
        ems_constraints: list[pd.DataFrame],
        commitments: list,
        tolerance: float,
        room: dict[str, tuple[np.ndarray, np.ndarray]] | None = None,
    ) -> tuple[dict[str, np.ndarray], dict[str, np.ndarray]]:
        """Per commodity and slot, the connection powers at which the plan sits on a price kink, NaN where it does not.

        Two kinks are returned: the price kink at zero, where the production price is below the consumption price or at or below zero,
        and the capacity kink, where the plan sits at the site capacity (within the float tolerance).
        A site capacity is a kink whether it is hard or breach-priced (soft), since the cost jumps by the breach price where the connection crosses it.
        Where the plan breaches a soft capacity on purpose, it is not at that capacity kink:
        the cost of the connection beyond it rises linearly (by the energy and breach prices), so the plan's own trade-off holds there.
        Only the window's largest breach is priced once more (the "any breach" price, per group of slots with the same capacity and price),
        so where two or more slots tie at that peak, and the plan traded it against its devices, the planned connection power is a capacity kink in each of them:
        a rise in one of them would raise the peak, while a drop leaves it to the others (see :meth:`_at_traded_peak_breach`).
        The plan traded the peak where, in the slots at it, a flexible device could still have moved the connection further beyond the capacity, and one back towards it (``room``, per commodity: up, down);
        where the devices went no further, the peak only reflects how far they go, so the peak is not a kink.
        Where both a hard and a soft capacity bind, the capacity kink is at the hard one.
        A plan held just below the capacity by a device's operation modes is not at the capacity kink; it may still be at the price kink.
        """
        n = len(ems_schedule[0])

        # Per-commodity energy prices, as embedded in the net-energy commitments.
        consumption_prices = {}
        production_prices = {}
        for c in commitments:
            name = getattr(c, "name", None)
            if isinstance(name, str) and name.endswith(" net energy"):
                commodity = name[: -len(" net energy")]
                consumption_prices[commodity] = np.asarray(
                    c.upwards_deviation_price, dtype=float
                )[:n]
                production_prices[commodity] = np.asarray(
                    c.downwards_deviation_price, dtype=float
                )[:n]

        site_capacities = self._site_capacities(
            commodity_to_devices, ems_constraints, commitments, len(ems_schedule), n
        )
        peak_breaches = self._peak_breach_capacities(commitments, n)
        price_kink_by_commodity = {}
        capacity_kink_by_commodity = {}
        for commodity, devices in commodity_to_devices.items():
            device_set = {k for k in devices if k < len(ems_schedule)}
            net = np.zeros(n)
            for k in device_set:
                net += ems_schedule[k].to_numpy(dtype=float)
            price_kink = np.full(n, np.nan)
            capacity_kink = np.full(n, np.nan)

            up = consumption_prices.get(commodity)
            down = production_prices.get(commodity)
            if up is not None and down is not None:
                production_cheaper = (down < up) & ~np.isclose(down, up)
                price_kink[production_cheaper | (down <= 0)] = 0.0

            # A soft capacity is a kink where the plan sits at it. Beyond it (a planned breach) the cost is linear, so no kink there.
            capacities = site_capacities[commodity]
            soft_max = capacities["soft max"]
            soft_min = capacities["soft min"]
            with np.errstate(invalid="ignore"):
                at_soft_max = ~np.isnan(soft_max) & (
                    np.abs(net - soft_max) <= tolerance
                )
                at_soft_min = ~np.isnan(soft_min) & (
                    np.abs(net - soft_min) <= tolerance
                )
            capacity_kink[at_soft_max] = soft_max[at_soft_max]
            capacity_kink[at_soft_min] = soft_min[at_soft_min]

            # The window's peak breach, where the plan traded it against its devices, is a kink at the planned connection power.
            at_peak = self._at_traded_peak_breaches(
                peak_breaches, commodity, net, room, tolerance
            )
            capacity_kink[at_peak] = net[at_peak]

            emax = capacities["hard max"]
            emin = capacities["hard min"]
            with np.errstate(invalid="ignore"):
                binding_max = ~np.isnan(emax) & (net >= emax - tolerance)
                binding_min = ~np.isnan(emin) & (net <= emin + tolerance)
            capacity_kink[binding_max] = emax[binding_max]
            capacity_kink[binding_min] = emin[binding_min]
            price_kink_by_commodity[commodity] = price_kink
            capacity_kink_by_commodity[commodity] = capacity_kink
        return price_kink_by_commodity, capacity_kink_by_commodity

    @staticmethod
    def _peak_breach_capacities(
        commitments: list, n: int
    ) -> dict[tuple[str, int], tuple[np.ndarray, np.ndarray]]:
        """Per commodity and direction (1 for consumption, -1 for production), the soft capacity of its peak breach commitment and its groups of slots.

        The peak breach commitments (named ``<commodity> any consumption breach`` and ``<commodity> any production breach``) price the largest breach of each group of slots once.
        The capacity is NaN where that price is zero.
        """
        peak_breaches = {}
        for c in commitments:
            name = getattr(c, "name", None)
            for suffix, sign, price_attr in (
                (" any consumption breach", 1, "upwards_deviation_price"),
                (" any production breach", -1, "downwards_deviation_price"),
            ):
                if not (isinstance(name, str) and name.endswith(suffix)):
                    continue
                quantity = np.asarray(c.quantity, dtype=float)[:n]
                price = np.asarray(getattr(c, price_attr), dtype=float)[:n]
                peak_breaches[(name[: -len(suffix)], sign)] = (
                    np.where(sign * price > 0, quantity, np.nan),
                    np.asarray(c.group)[:n],
                )
        return peak_breaches

    @classmethod
    def _at_traded_peak_breaches(
        cls,
        peak_breaches: dict[tuple[str, int], tuple[np.ndarray, np.ndarray]],
        commodity: str,
        net: np.ndarray,
        room: dict[str, tuple[np.ndarray, np.ndarray]] | None,
        tolerance: float,
    ) -> np.ndarray:
        """Per slot, whether the planned connection power ``net`` of the commodity sits at a tied and traded peak breach, in either direction (see :meth:`_at_traded_peak_breach`)."""
        n = len(net)
        room_up, room_down = (room or {}).get(
            commodity, (np.zeros(n, dtype=bool), np.zeros(n, dtype=bool))
        )
        at_peak = np.zeros(n, dtype=bool)
        for sign, room_beyond, room_back in (
            (1, room_up, room_down),
            (-1, room_down, room_up),
        ):
            if (commodity, sign) not in peak_breaches:
                continue
            capacity, groups = peak_breaches[(commodity, sign)]
            at_peak |= cls._at_traded_peak_breach(
                sign * (net - capacity), groups, room_beyond, room_back, tolerance
            )
        return at_peak

    @staticmethod
    def _at_traded_peak_breach(
        breach: np.ndarray,
        groups: np.ndarray,
        room_beyond: np.ndarray,
        room_back: np.ndarray,
        tolerance: float,
    ) -> np.ndarray:
        """Per slot, whether the plan sits at the peak breach of its group of slots, tied with another slot, and traded that peak.

        ``breach`` is how far the planned connection power is beyond the soft capacity (NaN where its peak breach costs nothing),
        ``groups`` the groups of slots whose peak breach is priced once,
        and ``room_beyond`` and ``room_back`` whether a flexible device could still have moved the connection further beyond the capacity, or back towards it.
        Only where two or more slots tie at the peak (within the float tolerance) is the planned connection power a kink:
        a rise in one of them raises the peak, while a drop in one of them leaves it to the others.
        In a slot alone at the peak, a drop lowers the peak as much as a rise raises it, so the peak price adds to the cost on both sides alike.
        The plan traded a tied peak where, in the slots at it, it left room both ways:
        room beyond shows the plan stopped raising the peak because of its price, rather than because its devices went no further,
        and room back shows it did not lower the peak either, where a drop costs no peak price.
        """
        at_peak = np.zeros(len(breach), dtype=bool)
        with np.errstate(invalid="ignore"):
            breached = ~np.isnan(breach) & (breach > tolerance)
        for group in np.unique(groups):
            in_group = breached & (groups == group)
            if not in_group.any():
                continue
            peak = np.max(breach[in_group])
            at_group_peak = in_group & (breach >= peak - tolerance)
            if (
                at_group_peak.sum() > 1
                and (at_group_peak & room_beyond).any()
                and (at_group_peak & room_back).any()
            ):
                at_peak |= at_group_peak
        return at_peak

    def _compute_reaction_rules(  # noqa: C901
        self,
        sensors: list,
        ems_schedule: list[pd.Series],
        device_constraints: list[pd.DataFrame],
        ems_constraints: list[pd.DataFrame],
        commitments: list,
        initial_stock: list[float],
        resolution: timedelta,
    ) -> list[dict]:
        """Compute the per-slot reaction rule of each flexible device that set ``react``, see :ref:`reaction_rules`.

        Per slot, the client takes the setpoint the device's response curve gives for the deviation ``dev = m_uncontrolled - reference``,
        where ``m_uncontrolled`` is the measured uncontrolled power at the connection.

        Per flexible device and slot, this returns:

        - ``p``: the planned power (MW, consumption positive), the schedule itself;
        - ``react``: 1 where the device reacts, 0 otherwise (internal, as is ``band``: neither is served or stored with the scheduling job).
          On the kink, the device reacts wherever it has room to move; off the kink, where its curve is not flat.
          The intended power is the capacity where a capacity binds (hard, or breach-priced and met), the planned connection power at the window's traded peak breach, else the price kink (see :meth:`_intended_connection_power`),
          the same for every reacting device, whatever it could reach itself.
          The plan is at the kink when its connection power equals the intended power (within the float tolerance),
          when it misses the kink only because of the device's operation modes (see :meth:`_mode_shaped_miss`), or when a capacity binds (hard, or breach-priced and met, or breached at the window's traded peak breach, see :meth:`_intended_connection_power`);
          otherwise it is off the kink.
          Shares in between are reserved for a later version.
          Reacting devices form a chain in flex-model order, each absorbing what the devices before it could not; the client walks that chain.
          A device whose reaction time exceeds the scheduling resolution gets 0;
        - ``reference``: the uncontrolled power the plan is balanced against, uncontrolled as the client sees it:
          everything at the connection but the devices that get reaction rules, whose power the client subtracts from the meter.
          Normally the power the plan assumed for it: the inflexible device forecasts of the commodity, plus the plans of the flexible devices that did not set ``react``,
          so that such a device deviating from its plan counts as a deviation, while following its plan does not.
          Only where the device's operation modes keep the plan from balancing the connection exactly (see :meth:`_mode_shaped_miss`),
          it is the intended connection power minus the planned power of the devices that set ``react``, i.e. that reference shifted by the plan's miss:
          where the plan holds the connection at zero, the negative of the planned device power, and where a capacity binds, the capacity minus it;
        - ``band``: where the device reacts, every range the plan leaves feasible (see :meth:`_device_band_ranges`):
          the device's operation modes cut to its own limits, each narrowed by state-of-charge reachability under hard and soft limits alike,
          and dropped when reachability empties it.
          The band is the device's feasibility only; where the device moves is up to its curve.
          A device with react 0 gets the single range (p, p);
        - ``curve``: the device's response curve, as breakpoints ``(deviations, setpoints)`` (see :meth:`_response_curve`),
          or None where the device has no room to move; a flat curve is kept, and served flat.
          The curve alone says whether and how far the device moves off the kink:
          it knows every kink of the connection's cost (the price kink, site capacities, custom commitments), so it is not gated on any of them;
        - ``groups``: the groups the device belongs to, served next to its curve (see :meth:`_group_limits`).

        All values are in MW (consumption positive).
        Range sides are finite, since the scheduler requires a power capacity for every device.
        Soft (breach-priced) capacities do not narrow the band; only hard bounds do.
        So a band may reach past the device's own breach-priced consumption or production capacity, up to its power capacity,
        and it is the curve that weighs the breach price there (see :meth:`_group_kinks`).
        Each entry also carries ``retrigger_on_band_exit``, whether the client should trigger a new schedule when a reaction leaves its band.
        """
        num_flexible = len(sensors)
        if num_flexible == 0 or len(ems_schedule) == 0:
            return []
        index = ems_schedule[0].index
        n = len(index)
        tolerance = 1e-6  # MW, for numerical noise in the plan

        commodity_to_devices = self._reconstruct_commodity_to_devices()
        device_models = getattr(self, "_device_models", None) or []
        device_commodity = {
            d: (
                device_models[d].get("commodity", "electricity")
                if d < len(device_models)
                else "electricity"
            )
            for d in range(num_flexible)
        }

        flex_context = self.flex_context if isinstance(self.flex_context, dict) else {}
        # Not yet exposed through the public schema: the flex-context key `retrigger_on_band_exit` (default True).
        retrigger_on_band_exit = bool(flex_context.get("retrigger_on_band_exit", True))

        # Each device's full band (narrowed by its stock), and whether it can react at all.
        device_ranges: dict[int, list[list[tuple[float, float]]]] = {}
        can_react: dict[int, bool] = {}
        for d in range(num_flexible):
            device_model = device_models[d] if d < len(device_models) else {}
            # Not yet exposed through the public schema: the flex-model keys `reaction_directions`
            # (a subset of REACTION_DIRECTIONS, defaulting to all of them) and `reaction_time` (a timedelta, defaulting to no bound).
            directions = set(
                device_model.get("reaction_directions") or REACTION_DIRECTIONS
            )
            reaction_time = device_model.get("reaction_time") or timedelta(0)
            can_react[d] = (
                bool(device_model.get("react")) and reaction_time <= resolution
            )
            device_ranges[d] = self._device_band_ranges(
                d,
                ems_schedule,
                device_constraints,
                initial_stock,
                directions,
                tolerance,
            )

        # Per commodity and slot, whether a flexible device (reacting or not) could still move the connection up or down within its band,
        # in any direction, as the plan could (the reaction directions only limit the client).
        room = {
            c: (np.zeros(n, dtype=bool), np.zeros(n, dtype=bool))
            for c in commodity_to_devices
        }
        for d in range(num_flexible):
            commodity = device_commodity[d]
            if commodity not in room:
                continue
            ranges = device_ranges[d]
            device_model = device_models[d] if d < len(device_models) else {}
            if set(
                device_model.get("reaction_directions") or REACTION_DIRECTIONS
            ) != set(REACTION_DIRECTIONS):
                ranges = self._device_band_ranges(
                    d,
                    ems_schedule,
                    device_constraints,
                    initial_stock,
                    set(REACTION_DIRECTIONS),
                    tolerance,
                )
            p = ems_schedule[d].to_numpy(dtype=float)
            room[commodity][0][:] |= np.array(
                [ranges[t][-1][1] > p[t] + tolerance for t in range(n)], dtype=bool
            )
            room[commodity][1][:] |= np.array(
                [ranges[t][0][0] < p[t] - tolerance for t in range(n)], dtype=bool
            )

        # Per commodity: the planned power of the devices that set `react` and so get reaction rules (whose power the client subtracts from the meter),
        # whose complement in the planned net power is the uncontrolled power as planned, the plans of the flexible devices without `react` included.
        reacting_plan = {c: np.zeros(n) for c in commodity_to_devices}
        for d in range(num_flexible):
            commodity = device_commodity[d]
            opted_in = d < len(device_models) and device_models[d].get("react")
            if not opted_in or commodity not in reacting_plan:
                continue
            reacting_plan[commodity] += ems_schedule[d].to_numpy(dtype=float)
        planned_net = {}
        for commodity, devices in commodity_to_devices.items():
            planned_net[commodity] = sum(
                (
                    ems_schedule[k].to_numpy(dtype=float)
                    for k in devices
                    if k < len(ems_schedule)
                ),
                np.zeros(n),
            )
        price_kink, capacity_kink = self._intended_connection_power(
            commodity_to_devices,
            ems_schedule,
            ems_constraints,
            commitments,
            tolerance,
            room=room,
        )
        # Per commodity, the nearest site capacity above and below the connection power, hard or breach-priced.
        site_capacities = self._site_capacities(
            commodity_to_devices, ems_constraints, commitments, len(ems_schedule), n
        )

        # Per commodity and slot, the kink to hold: the capacity where the plan sits on it, else the price kink; NaN where there is none.
        # It is the same for every reacting device: a device's band limits what it can do, and the chain passes the rest on.
        intended = {
            c: np.where(
                np.isnan(capacity_kink.get(c, np.full(n, np.nan))),
                price_kink.get(c, np.full(n, np.nan)),
                capacity_kink.get(c, np.full(n, np.nan)),
            )
            for c in commodity_to_devices
        }

        # Per commodity and slot, the connection's kinks with the slope each adds to its cost, for the response curves (see :meth:`_response_curve`):
        # the price kink (the consumption price less the production price), hard site capacities, and breach-priced ones (their breach price).
        kink_slopes = self._kink_slopes(
            commodity_to_devices,
            site_capacities,
            price_kink,
            commitments,
            n,
            tolerance,
            planned_net=planned_net,
        )

        # Per reacting device: the commitments on its groups and the room their hard capacities leave it, and its own value of energy.
        # Computed up front, as a device's curve may take the devices after it in the chain into account (see :attr:`CURVE_CHAIN`).
        reacting = [
            d
            for d in range(num_flexible)
            if d < len(device_models) and device_models[d].get("react")
        ]
        plan_slopes = {}
        peak_kinks: dict[str, list] = {}
        if self.CURVE_DEVICE_VALUES:
            for commodity in {device_commodity[d] for d in reacting}:
                # The window's peak breach, seen from each slot with the other slots at their plans (see :meth:`_peak_breach_kinks`).
                peak_kinks[commodity] = self._peak_breach_kinks(
                    commitments, commodity, planned_net[commodity], n
                )
                plan_slopes[commodity] = self._connection_slopes(
                    commitments,
                    commodity,
                    site_capacities.get(commodity, {}),
                    planned_net[commodity],
                    tolerance,
                    peak_kinks=peak_kinks[commodity],
                )
        device_info: dict[int, dict] = {}
        for d in reacting:
            group_kinks, group_low, group_high = self._group_kinks(
                d,
                ems_schedule,
                ems_constraints,
                commitments,
                [set(devices) for devices in commodity_to_devices.values()],
                n,
                commodity_to_devices_keys=list(commodity_to_devices),
            )
            info = dict(
                group_kinks=group_kinks,
                group_low=group_low,
                group_high=group_high,
                values_up=None,
                values_down=None,
                own_costs=None,
            )
            if self.CURVE_DEVICE_VALUES:
                commodity = device_commodity[d]
                plan_below, plan_above = plan_slopes[commodity]
                info["own_costs"] = self._device_setpoint_costs(
                    d,
                    ems_schedule,
                    device_constraints,
                    initial_stock,
                    plan_below,
                    plan_above,
                    kink_slopes[commodity],
                    planned_net[commodity],
                    [
                        [self._unlabeled_kink(kink) for kink in slot]
                        for slot in group_kinks
                    ],
                    device_ranges[d],
                    tolerance,
                    commitments=commitments,
                    group_low=group_low,
                    group_high=group_high,
                )
            if info["own_costs"] is not None:
                # What the energy is worth is in the device's own costs; its values only need to lie between the connection's marginal prices.
                info["values_up"], info["values_down"] = plan_above, plan_below
            elif self.CURVE_DEVICE_VALUES:
                info["values_up"], info["values_down"] = self._device_energy_values(
                    d,
                    ems_schedule,
                    device_constraints,
                    initial_stock,
                    plan_below,
                    plan_above,
                    tolerance,
                    commitments=commitments,
                    kinks=kink_slopes[commodity],
                    planned_connection_power=planned_net[commodity],
                    group_kinks=group_kinks,
                    group_low=group_low,
                    group_high=group_high,
                )
                if self.CURVE_VALUE_STEPS and self.CURVE_DEVICE_VALUES is True:
                    # Where the device's value of energy drops as it moves further, as kinks in its own power, next to its groups' ones.
                    value_kinks = self._device_energy_value_kinks(d, tolerance)
                    if value_kinks is not None:
                        info["group_kinks"] = [
                            list(group) + value
                            for group, value in zip(group_kinks, value_kinks)
                        ]
            # The groups the device belongs to, each with its own reference and range, served next to the curve:
            # the client keeps each group within its range from what the group's devices actually do, so the curve leaves the groups' limits out,
            # for the device itself and for the devices after it that its curve takes into account (see :attr:`CURVE_CHAIN`).
            info["groups"] = self._group_limits(
                d,
                sensors,
                ems_schedule,
                ems_constraints,
                commitments,
                n,
            )
            served_groups = {
                f"group:{g['group']}" for slot in info["groups"] for g in slot
            }
            # Every kink, the groups' ones included, for the curves of the groups with a breach-priced limit (see :meth:`_group_curves`).
            info["group_kinks_all"] = [
                [self._unlabeled_kink(kink) for kink in slot]
                for slot in info["group_kinks"]
            ]
            # The same, with each kink's group label, so that the group curves can move a group's kinks to the room the other members leave.
            info["group_kinks_labeled"] = [
                [tuple(kink) for kink in slot] for slot in info["group_kinks"]
            ]
            # Kinks of the device's own value of energy carry no group label, and stay.
            info["group_kinks"] = [
                [
                    self._unlabeled_kink(kink)
                    for kink in slot
                    if len(kink) < 3 or kink[2] not in served_groups
                ]
                for slot in info["group_kinks"]
            ]
            device_info[d] = info

        def cut_ranges(d: int, t: int) -> list[tuple[float, float]]:
            """Device ``d``'s ranges in slot ``t``: every group's limits are served next to the curves for the client to keep (see :meth:`_group_limits`), so no group cuts them here.

            A device with a cost of its own per setpoint gets a range per convex piece of that cost (see :meth:`_device_setpoint_costs`).
            """
            costs = own_costs(d, t)
            if costs is not None:
                return [(cost.xs[0], cost.xs[-1]) for cost in costs]
            return device_ranges[d][t]

        def own_costs(d: int, t: int) -> list[ConvexPWL] | None:
            costs = device_info[d]["own_costs"]
            return None if costs is None else costs[t]

        def has_room(d: int, t: int) -> bool:
            ranges = device_ranges[d][t]
            return can_react[d] and (
                len(ranges) > 1 or ranges[0][1] - ranges[0][0] > tolerance
            )

        def downstream_of(d: int, t: int, all_kinks: bool = False) -> list[dict]:
            """The devices after ``d`` in the chain that can move in slot ``t``, for its response curve, if :attr:`CURVE_CHAIN` is ``"joint"``.

            With ``all_kinks``, their kinks include their groups' breach-priced ones (for the group curves, see :meth:`_group_curves`).
            """
            if self.CURVE_CHAIN != "joint" or not self.CURVE_DEVICE_VALUES:
                return []
            later = []
            for d2 in reacting:
                if d2 <= d or device_commodity[d2] != device_commodity[d]:
                    continue
                if not has_room(d2, t) or not cut_ranges(d2, t):
                    continue
                info = device_info[d2]
                later.append(
                    dict(
                        ranges=cut_ranges(d2, t),
                        p=float(ems_schedule[d2].iloc[t]),
                        value_up=float(info["values_up"][t]),
                        value_down=float(info["values_down"][t]),
                        device_kinks=info[
                            "group_kinks_all" if all_kinks else "group_kinks"
                        ][t],
                        own_costs=own_costs(d2, t),
                    )
                )
            return later

        entries = []
        for d in range(num_flexible):
            # Only a device that opted in gets reaction rules; the others get no entry, and so no `reaction` array.
            if d not in device_info:
                continue
            p = ems_schedule[d].to_numpy(dtype=float)
            commodity = device_commodity[d]
            kinks = (
                capacity_kink.get(commodity, np.full(n, np.nan)),
                price_kink.get(commodity, np.full(n, np.nan)),
            )
            uncontrolled_plan = planned_net.get(
                commodity, np.zeros(n)
            ) - reacting_plan.get(commodity, np.zeros(n))
            reference = uncontrolled_plan.copy()
            reacts = np.zeros(n)
            bands = []
            responses: list = []
            # The groups the device belongs to (served next to its curve), and the kinks its curve still counts (see the pre-pass above).
            groups = device_info[d]["groups"]
            group_kinks = device_info[d]["group_kinks"]
            in_soft_group = any(
                "hard-range" in group for slot in groups for group in slot
            )
            soft_responses: list = []
            soft_curve_at: list = [None] * n

            def curve_ranges(t: int) -> list[tuple[float, float]]:
                """The device's ranges in slot ``t``; the room its groups leave it is the client's to keep (see :meth:`_group_limits`)."""
                return cut_ranges(d, t)

            device_kink_slopes = self._device_kinks_for(
                d, kink_slopes.get(commodity, [[]] * n)
            )
            values_up = device_info[d]["values_up"]
            values_down = device_info[d]["values_down"]
            if not self.CURVE_DEVICE_VALUES:
                # Without the device's own value of energy, a device with a stock counts its groups' kinks at the plan both ways, as the connection's (see :meth:`_device_kinks_for`).
                group_kinks = self._device_kinks_for(d, group_kinks)
            if self.CURVE_DEVICE_VALUES:
                # With the device's own value of energy, every kink at the plan counts one way, measured from the slope below (see :meth:`_response_curve`).
                device_kink_slopes = kink_slopes.get(commodity, [[]] * n)
                plan_below, plan_above = plan_slopes[commodity]

            def curve_in_slot(t: int, *args, device: int = d, **kwargs):
                """The device's response curve in slot ``t`` (see :meth:`_response_curve`), with the device and slot named in any error from checking its segments.

                The device is bound when this is defined, as a group curve may build the curve again later (see :meth:`_group_curves`).
                """
                try:
                    return self._response_curve(*args, **kwargs)
                except ResponseCurveSegmentError as error:
                    raise ResponseCurveSegmentError(
                        f"Device {sensors[device]}, slot {t} ({index[t]}): {error}"
                    ) from error

            def device_value(t: int, curve_connection_power: float):
                """The device's value of energy in slot ``t``, with the connection's marginal prices just below and above the planned connection power the curve sees."""
                if values_up is None:
                    return None
                if abs(curve_connection_power - planned_net[commodity][t]) <= tolerance:
                    # The planned connection power, whose slopes are known already.
                    return (
                        float(plan_below[t]),
                        float(plan_above[t]),
                        float(values_up[t]),
                        float(values_down[t]),
                    )
                below, above = self._connection_slopes(
                    commitments,
                    commodity,
                    site_capacities.get(commodity, {}),
                    np.full(n, curve_connection_power),
                    tolerance,
                    peak_kinks=peak_kinks.get(commodity),
                )
                return (
                    float(below[t]),
                    float(above[t]),
                    float(values_up[t]),
                    float(values_down[t]),
                )

            def soft_response(t: int, curve_connection_power: float):
                """The device's curve with its groups' breach-priced kinks counted, for the group curves (see :meth:`_group_curves`).

                Also keeps, in ``soft_curve_at``, how to build it again with one group's kinks moved,
                for a group curve to count the room the other members leave the device.
                """
                soft_curve_at[t] = None
                if not in_soft_group:
                    return None
                build = functools.partial(
                    curve_in_slot,
                    t,
                    curve_ranges(t),
                    float(p[t]),
                    curve_connection_power,
                    device_kink_slopes[t],
                    tolerance,
                    energy_value=device_value(t, curve_connection_power),
                    downstream=downstream_of(d, t, all_kinks=True),
                    own_costs=own_costs(d, t),
                )
                soft_curve_at[t] = (build, device_info[d]["group_kinks_labeled"][t])
                return build(device_kinks=device_info[d]["group_kinks_all"][t])

            for t in range(n):
                soft_responses.append(None)
                ranges = device_ranges[d][t]
                room = len(ranges) > 1 or ranges[0][1] - ranges[0][0] > tolerance
                if not (can_react[d] and room):
                    bands.append([(float(p[t]), float(p[t]))])
                    responses.append(None)
                    continue
                # The device's response curve: its setpoint for each deviation, across its holes and every kink at once.
                curve_connection_power = float(
                    planned_net[commodity][t] + reference[t] - uncontrolled_plan[t]
                )
                responses.append(
                    curve_in_slot(
                        t,
                        curve_ranges(t),
                        float(p[t]),
                        curve_connection_power,
                        device_kink_slopes[t],
                        tolerance,
                        device_kinks=group_kinks[t],
                        energy_value=device_value(t, curve_connection_power),
                        downstream=downstream_of(d, t),
                        own_costs=own_costs(d, t),
                    )
                )
                soft_responses[t] = soft_response(t, curve_connection_power)
                intended_power = intended[commodity][t]
                connection_power = planned_net[commodity][t]
                mode_shaped_miss = False
                at_kink = False
                if not np.isnan(intended_power):
                    mode_shaped_miss = self._mode_shaped_miss(
                        ranges,
                        intended_power - uncontrolled_plan[t],
                        float(reacting_plan[commodity][t]),
                        tolerance,
                    )
                    at_kink = (
                        abs(connection_power - intended_power) <= tolerance
                        or mode_shaped_miss
                        or not np.isnan(kinks[0][t])
                    )
                if mode_shaped_miss:
                    reference[t] = intended_power - reacting_plan[commodity][t]
                    curve_connection_power = float(
                        connection_power + reference[t] - uncontrolled_plan[t]
                    )
                    responses[-1] = curve_in_slot(
                        t,
                        curve_ranges(t),
                        float(p[t]),
                        curve_connection_power,
                        device_kink_slopes[t],
                        tolerance,
                        device_kinks=group_kinks[t],
                        energy_value=device_value(t, curve_connection_power),
                        downstream=downstream_of(d, t),
                        own_costs=own_costs(d, t),
                    )
                    soft_responses[t] = soft_response(t, curve_connection_power)
                if at_kink:
                    # On the kink, the device absorbs every deviation, within its band.
                    reacts[t] = 1.0
                    bands.append(ranges)
                    continue
                # Off the kink, the curve alone says whether and how far the device moves:
                # it knows the kinks of the connection's cost (the price kink, site capacities, custom commitments), so a flat curve is served flat.
                setpoints = responses[-1][1]
                if max(setpoints) - min(setpoints) <= tolerance:
                    bands.append([(float(p[t]), float(p[t]))])
                    # The device keeps to its plan, so it gives its groups no room to breach either (see :meth:`_group_curves`).
                    soft_responses[t] = None
                    soft_curve_at[t] = None
                    continue
                reacts[t] = 1.0
                bands.append(ranges)

            data = pd.DataFrame(
                {
                    "p": p,
                    "react": reacts,
                    "reference": reference,
                    "band": pd.Series(bands, index=index, dtype=object),
                    "curve": pd.Series(responses, index=index, dtype=object),
                    "groups": pd.Series(groups, index=index, dtype=object),
                },
                index=index,
            )
            # The rule data is deliberately not rounded here:
            # the API converts it to the unit of the served schedule values, so full precision keeps band and plan consistent.
            entries.append(
                {
                    "name": "reaction_rule",
                    "sensor": sensors[d],
                    "data": data,
                    "unit": "MW",
                    "retrigger_on_band_exit": retrigger_on_band_exit,
                    "_device": d,
                    "_soft_curves": soft_responses,
                    "_soft_curve_at": soft_curve_at,
                }
            )
        self._group_curves(entries, reacting, device_commodity, ems_schedule, n)
        for entry in entries:
            entry.pop("_device")
            entry.pop("_soft_curves")
            entry.pop("_soft_curve_at")
        return entries

    @staticmethod
    def _group_curves(  # noqa: C901
        entries: list[dict],
        reacting: list[int],
        device_commodity: dict,
        ems_schedule: list[pd.Series],
        n: int,
        tolerance: float = 1e-9,
    ) -> None:
        """Add to each group with a breach-priced limit a curve of how far its flow pays to deviate, per deviation of the uncontrolled power, as ``[deviation, group deviation]`` pairs (MW).

        The client keeps such a group within its breach-priced range, unless the curve takes it further at the deviation it sees (up to the hard range):
        then breaching the group's limit costs less than what the connection would cost otherwise, so the group gives way.
        The curve walks the chain with each device's curve counting its groups' breach-priced kinks, and sums the moves of the group's members.
        Where the members count for different shares, that walk may let a member with a small share move before one with a large share, as it breaches the limit for less.
        A client cannot know: it gives the group's room to the devices in their order. So the group then gets the room for the same summed move, made in that order (see ``client_walk``).
        The curve is exact: every device's curve is piecewise linear in the residual deviation it sees, so the walk is piecewise linear in the deviation,
        and its breakpoints are found device by device, in chain order:
        where the residual a device sees crosses a point of its curves, where a member's cap starts or stops binding, and where the group meets its hard range.
        Between two breakpoints the walk is linear, so it is evaluated inside each piece and extended to the piece's ends;
        where the two sides of a breakpoint differ, the curve jumps there (a repeated deviation, as in a device's curve).
        """
        by_device = {entry["_device"]: entry for entry in entries}
        for entry in entries:
            for t in range(n):
                for group in entry["data"]["groups"].iloc[t] or []:
                    if "hard-range" not in group or "curve" in group:
                        continue
                    d0 = entry["_device"]
                    chain = [
                        d
                        for d in reacting
                        if d in by_device
                        and device_commodity[d] == device_commodity[d0]
                    ]

                    def curve_of(d: int, soft: bool = False):
                        if soft and by_device[d]["_soft_curves"][t] is not None:
                            return by_device[d]["_soft_curves"][t]
                        return by_device[d]["data"]["curve"].iloc[t]

                    span = 0.0
                    for d in chain:
                        curve = curve_of(d, soft=True)
                        if curve is not None:
                            span += (
                                max(curve[1])
                                - min(curve[1])
                                + max(abs(x) for x in curve[0])
                            )
                    span = max(span, 1e-6)
                    # The share of each member's power that counts towards the group, by its sensor.
                    member_shares = dict(zip(group["members"], group["shares"]))
                    soft_low, soft_high = group["range"]
                    hard_low, hard_high = group["hard-range"]
                    label = f"group:{group['group']}"
                    penalty_cache: dict = {}

                    def penalty_curve(d: int, side: int):
                        """Member ``d``'s curve with this group's breach price on its whole move up (``side`` 1) or down (``side`` -1), or None.

                        Its soft curve has the group's kink where the other members' plans put it, at ``p + soft_high`` (or ``p + soft_low``) in its own power, with the group's room divided by the member's share;
                        moved to its plan, the breach costs from the first kW on.
                        With the room the members before it leave at ``room``, the member's move with the group's kink there is its move without the kink where that stays within the room,
                        and otherwise the room, or further where even the breach price from the first kW on pays (its move on this curve, if it moves that way):
                        for costs that grow ever steeper, the cheapest move past a kink is either at the kink or where it would be with the kink's price paid throughout.
                        """
                        key = (d, side)
                        if key in penalty_cache:
                            return penalty_cache[key]
                        stored = by_device[d]["_soft_curve_at"][t]
                        curve = None
                        if stored is not None:
                            build, kinks = stored
                            p = float(ems_schedule[d].iloc[t])
                            share = member_shares[by_device[d]["sensor"]]
                            limit = p + (soft_high if side > 0 else soft_low) / share
                            moved_kinks = []
                            matched = False
                            for kink in kinks:
                                if (
                                    len(kink) > 2
                                    and kink[2] == label
                                    and abs(kink[0] - limit) <= tolerance
                                ):
                                    moved_kinks.append((p, kink[1]))
                                    matched = True
                                else:
                                    moved_kinks.append(
                                        StorageScheduler._unlabeled_kink(kink)
                                    )
                            if matched:
                                # Only a side with a breach-priced limit of this group has a breach to pay.
                                curve = build(device_kinks=moved_kinks)
                        penalty_cache[key] = curve
                        return curve

                    def walk(x: float, stage: int | None = None) -> list[float]:
                        """Walk the chain at deviation ``x``.

                        With a ``stage``, stop at that device of the chain and return what decides its move:
                        first the residual it sees, then (for a member) the quantities whose sign change makes its cap start or stop binding.
                        Without one, return the members' summed move, each counting for its share, and the same with each counting in full.
                        """
                        residual = float(x)
                        moved = 0.0
                        moved_in_full = 0.0
                        for k, d in enumerate(chain):
                            curve = curve_of(d)
                            if curve is None:
                                if k == stage:
                                    return [residual]
                                continue
                            p = float(ems_schedule[d].iloc[t])
                            move = evaluate_curve(list(zip(*curve)), residual) - p
                            if by_device[d]["sensor"] in member_shares:
                                # The member moves freely within the room the members before it leave,
                                # and past it as far as breaching pays to it (see ``penalty_curve``).
                                # In the member's own power, that room is divided by its share.
                                share = member_shares[by_device[d]["sensor"]]
                                room_high = (soft_high - moved) / share
                                room_low = (soft_low - moved) / share
                                quantities = [residual, room_high, room_low]
                                up, down = max(room_high, 0.0), min(room_low, 0.0)
                                for side in (1, -1):
                                    curve_pen = penalty_curve(d, side)
                                    if curve_pen is None:
                                        continue
                                    move_pen = (
                                        evaluate_curve(list(zip(*curve_pen)), residual)
                                        - p
                                    )
                                    if side > 0:
                                        quantities.append(move_pen - up)
                                        up = max(up, move_pen)
                                    else:
                                        quantities.append(move_pen - down)
                                        down = min(down, move_pen)
                                quantities += [move - up, move - down]
                                if k == stage:
                                    return quantities
                                move = min(max(move, down), up)
                                moved += share * move
                                moved_in_full += move
                            elif k == stage:
                                return [residual]
                            residual += move
                        return [moved, moved_in_full]

                    def client_walk(x: float, stage: int | None = None) -> list[float]:
                        """Walk the chain at deviation ``x`` as a client does: each device makes the move of its served curve, until the members have moved as much as in ``walk``.

                        With a ``stage``, stop at that device of the chain and return what decides its move, as ``walk`` does.
                        Without one, return the members' summed move, each counting for its share.
                        """
                        residual = float(x)
                        moved = 0.0
                        left = walk(x)[1]
                        for k, d in enumerate(chain):
                            curve = curve_of(d)
                            if curve is None:
                                if k == stage:
                                    return [residual]
                                continue
                            p = float(ems_schedule[d].iloc[t])
                            move = evaluate_curve(list(zip(*curve)), residual) - p
                            share = member_shares.get(by_device[d]["sensor"])
                            if k == stage:
                                return [residual] + (
                                    [] if share is None else [left, move, move - left]
                                )
                            if share is not None:
                                move = min(max(move, min(left, 0.0)), max(left, 0.0))
                                left -= move
                                moved += share * move
                            residual += move
                        return [moved]

                    def ends(a: float, b: float, stage: int | None = None, walk=walk):
                        """The walk's quantities at both ends of a piece ``(a, b)`` on which it is linear, as the limits from inside the piece."""
                        v1 = walk(a + (b - a) / 3, stage)
                        v2 = walk(a + 2 * (b - a) / 3, stage)
                        return (
                            [2 * u1 - u2 for u1, u2 in zip(v1, v2)],
                            [2 * u2 - u1 for u1, u2 in zip(v1, v2)],
                        )

                    def split(
                        xs: list[float], stage: int | None, levels_of, walk=walk
                    ) -> list[float]:
                        """Add to the breakpoints ``xs`` where a quantity of the walk crosses one of its levels inside a piece."""
                        found = []
                        for a, b in zip(xs, xs[1:]):
                            at_a, at_b = ends(a, b, stage, walk)
                            for i, (va, vb) in enumerate(zip(at_a, at_b)):
                                if vb == va:
                                    continue
                                for level in levels_of(i):
                                    if min(va, vb) < level < max(va, vb):
                                        found.append(
                                            a + (level - va) / (vb - va) * (b - a)
                                        )
                        # Float noise must not split a breakpoint in two.
                        merged = []
                        for x in sorted(xs + found):
                            if not merged or x - merged[-1] > 1e-12:
                                merged.append(x)
                        merged[-1] = xs[-1]
                        return merged

                    xs = [-span, span]
                    for k, d in enumerate(chain):
                        curve = curve_of(d)
                        if curve is None:
                            continue
                        curve_points = set(curve[0])
                        soft_curve = curve_of(d, soft=True)
                        if soft_curve is not None:
                            curve_points |= set(soft_curve[0])
                        if by_device[d]["sensor"] in member_shares:
                            for side in (1, -1):
                                curve_pen = penalty_curve(d, side)
                                if curve_pen is not None:
                                    curve_points |= set(curve_pen[0])
                        # Where the device's residual crosses a point of its curves,
                        xs = split(
                            xs, k, lambda i: sorted(curve_points) if i == 0 else []
                        )
                        # and where a member's cap starts or stops binding.
                        if by_device[d]["sensor"] in member_shares:
                            xs = split(xs, k, lambda i: [0.0] if i > 0 else [])
                    group_walk = walk
                    member_shares_in_chain = {
                        member_shares[by_device[d]["sensor"]]
                        for d in chain
                        if by_device[d]["sensor"] in member_shares
                    }
                    if len(member_shares_in_chain) > 1:
                        group_walk = client_walk
                        for k, d in enumerate(chain):
                            curve = curve_of(d)
                            if curve is None:
                                continue
                            # Where the residual the device then sees crosses a point of its curve, and where the members' summed move is reached.
                            curve_points = set(curve[0])
                            xs = split(
                                xs,
                                k,
                                lambda i: sorted(curve_points) if i == 0 else [],
                                client_walk,
                            )
                            xs = split(
                                xs, k, lambda i: [0.0] if i > 0 else [], client_walk
                            )
                    # Never past the group's hard range, so that the curve's span is all a client needs of it (the hard range itself is not served).
                    xs = split(
                        xs,
                        None,
                        lambda i: [hard_low, hard_high] if i == 0 else [],
                        group_walk,
                    )
                    # Each breakpoint gets the walk's limits from either side: one point, or two at a jump.
                    pieces = [ends(a, b, walk=group_walk) for a, b in zip(xs, xs[1:])]
                    points = [[xs[0], pieces[0][0][0]]]
                    for i in range(1, len(xs) - 1):
                        left, right = pieces[i - 1][1][0], pieces[i][0][0]
                        if abs(left - right) > tolerance:
                            points += [[xs[i], left], [xs[i], right]]
                        else:
                            points.append([xs[i], right])
                    points.append([xs[-1], pieces[-1][1][0]])
                    points = [
                        [float(x), float(min(max(move, hard_low), hard_high)) + 0.0]
                        for x, move in points
                    ]
                    # Thin to the points where the slope changes, keeping both points of a jump.
                    curve = [points[0]]
                    for i in range(1, len(points) - 1):
                        (x0, y0), (x1, y1), (x2, y2) = (
                            curve[-1],
                            points[i],
                            points[i + 1],
                        )
                        if x1 == x0 or x2 == x1:
                            curve.append(points[i])
                            continue
                        if abs((y1 - y0) / (x1 - x0) - (y2 - y1) / (x2 - x1)) > 1e-6:
                            curve.append(points[i])
                    curve.append(points[-1])
                    # The same group of every member in this slot gets the same curve.
                    for other in entries:
                        for g in other["data"]["groups"].iloc[t] or []:
                            if g.get("group") == group["group"]:
                                g["curve"] = curve

    def compute(  # noqa: C901
        self, skip_validation: bool = False
    ) -> SchedulerOutputType:
        """Schedule a battery or Charge Point based directly on the latest beliefs regarding market prices within the specified time window.
        For the resulting consumption schedule, consumption is defined as positive values.

        :param skip_validation: If True, skip validation of constraints specified in the data.
        :returns:               The computed schedule.
        """

        (
            sensors,
            start,
            end,
            resolution,
            soc_at_start,
            device_constraints,
            ems_constraints,
            commitments,
        ) = self._prepare(skip_validation=skip_validation)

        initial_stock = [0] * len(soc_at_start)

        for stock_id, devices in self.stock_groups.items():
            d0 = devices[0]
            s = soc_at_start[d0]

            value = s * (timedelta(hours=1) / resolution) if s is not None else 0

            for d in devices:
                initial_stock[d] = value

        ems_schedule, expected_costs, scheduler_results, model = device_scheduler(
            device_constraints=device_constraints,
            ems_constraints=ems_constraints,
            ems_constraint_groups=self.ems_constraint_groups,
            ems_constraint_shares=(
                self.ems_constraint_shares if any(self.ems_constraint_shares) else None
            ),
            commitments=commitments,
            initial_stock=initial_stock,
            stock_groups=self.stock_groups,
            coupling_groups=self.coupling_groups if self.coupling_groups else None,
            balance_groups=getattr(self, "balance_groups", None) or None,
            device_power_bands=[
                dc.attrs.get("operation_modes") for dc in device_constraints
            ],
        )
        if "infeasible" in (tc := scheduler_results.solver.termination_condition):
            raise InfeasibleProblemException(tc)
        if tc == "maxTimeLimit":
            current_app.logger.warning(time_limit_warning(scheduler_results))
        device_constraints = self._apply_planned_mode_efficiencies(
            device_constraints, model
        )
        device_constraints = self._apply_stock_delta_slack(
            device_constraints,
            model,
            sensors,
            resolution,
            currency_unit=self.flex_context.get("shared_currency_unit", "EUR"),
        )

        # Obtain the storage schedule from all device schedules within the EMS
        storage_schedule = dict()
        # Accumulate schedules when multiple devices share the same sensor.
        for d, sensor in enumerate(sensors):
            if sensor is not None and sensor not in storage_schedule:
                storage_schedule[sensor] = ems_schedule[d]
            elif sensor is not None and sensor in storage_schedule:
                storage_schedule[sensor] += ems_schedule[d]

        group_output_schedules = self._add_group_schedules(
            storage_schedule, ems_schedule
        )

        # Obtain the aggregate power schedule, too, if the flex-context states the associated sensor. Fill with the sum of schedules made here.
        # Restricted to electricity devices (flexible and inflexible), per decision.
        aggregate_power_sensor = self.flex_context.get("aggregate_power", None)
        if isinstance(aggregate_power_sensor, Sensor):
            electricity_devices = self._electricity_device_indices()
            storage_schedule[aggregate_power_sensor] = pd.concat(
                [ems_schedule[d] for d in electricity_devices if d < len(ems_schedule)],
                axis=1,
            ).sum(axis=1)
        # Compute per-commodity aggregate power flows for aggregate-consumption and aggregate-production sensors
        self._compute_commodity_aggregate_schedules(storage_schedule, ems_schedule)

        # Convert each device schedule to the unit of the device's power sensor
        storage_schedule = {
            sensor: convert_units(
                storage_schedule[sensor],
                "MW",
                sensor.unit,
                event_resolution=duration_of_events_around(
                    storage_schedule[sensor], sensor
                ),
            )
            for sensor in storage_schedule.keys()
            if sensor is not None
        }

        # Use the filtered device_models (stored during _prepare) not self.flex_model
        # because stock_groups was rebuilt with device indices, not original indices
        flex_model_for_soc = getattr(self, "_device_models", None)
        if flex_model_for_soc is None:
            # Fallback: reconstruct if not available (shouldn't happen in normal flow)
            flex_model_for_soc = (
                self.flex_model.copy()
                if isinstance(self.flex_model, dict)
                else [fm for fm in self.flex_model if fm.get("sensor") is not None]
            )

        if not isinstance(flex_model_for_soc, list):
            flex_model_for_soc = [flex_model_for_soc]

        soc_schedule, soc_schedule_mwh = self._build_soc_schedule(
            flex_model=flex_model_for_soc,
            ems_schedule=ems_schedule,
            soc_at_start=soc_at_start,
            device_constraints=device_constraints,
            stock_groups=self.stock_groups,
            resolution=resolution,
        )

        consumption_production_schedule = self._build_consumption_production_schedules(
            flex_model_for_soc, ems_schedule
        )
        self._merge_group_output_schedules(
            consumption_production_schedule, group_output_schedules
        )

        # Resample each device schedule to the resolution of the device's power sensor
        if self.resolution is None:
            storage_schedule = {
                sensor: resample_schedule(storage_schedule[sensor], sensor)
                for sensor in storage_schedule.keys()
                if sensor is not None
            }
            consumption_production_schedule = {
                sensor: resample_schedule(
                    consumption_production_schedule[sensor], sensor
                )
                for sensor in consumption_production_schedule.keys()
            }

        # Round schedule
        if self.round_to_decimals:
            storage_schedule = {
                sensor: storage_schedule[sensor].round(self.round_to_decimals)
                for sensor in storage_schedule.keys()
                if sensor is not None
            }
            soc_schedule = {
                sensor: soc_schedule[sensor].round(self.round_to_decimals)
                for sensor in soc_schedule.keys()
            }
            consumption_production_schedule = {
                sensor: consumption_production_schedule[sensor].round(
                    self.round_to_decimals
                )
                for sensor in consumption_production_schedule.keys()
            }
            # Round the MWh SoC schedule to the same precision so that violation
            # detection does not flag floating-point epsilon differences.
            soc_schedule_mwh = {
                d: series.round(self.round_to_decimals)
                for d, series in soc_schedule_mwh.items()
            }

        if self.return_multiple:
            unresolved, resolved = self._compute_unresolved_targets(
                flex_model_for_soc, soc_schedule_mwh, start, end, resolution
            )
            # A device's power sensor may itself be one of its declared consumption/
            # production output sensors — for example, a flex-model entry that
            # references its power sensor only via a nested output reference, like
            # {"consumption": {"sensor": ...}} (see _resolve_power_sensor). Such a
            # sensor already receives its schedule via the consumption/production
            # outputs below, which is the semantically correct single entry to keep:
            # the sign conventions for output sensors are defined on that path (see
            # _build_consumption_production_schedules), and the scheduling service
            # resolves the sign via the consumption_is_positive attribute set on
            # output sensors. Emitting a second ("storage_schedule") entry for the
            # same sensor would save duplicate beliefs within one scheduling-job
            # transaction, violating the timed_belief primary key and failing the
            # whole job.
            output_sensor_ids = {
                sensor.id for sensor in consumption_production_schedule.keys()
            }
            storage_schedules = [
                {
                    "name": "storage_schedule",
                    "sensor": sensor,
                    "data": storage_schedule[sensor],
                    "unit": sensor.unit,
                }
                for sensor in storage_schedule.keys()
                if sensor is not None and sensor.id not in output_sensor_ids
            ]
            commitment_costs = [
                {
                    "name": "commitment_costs",
                    "data": report_commitment_costs_by_name(
                        commitments, model.commitment_costs.values()
                    ),
                    "unit": self.flex_context["shared_currency_unit"],
                },
            ]
            stock_values = (
                [{"name": "stock_values", "data": self.stock_values}]
                if self.stock_values
                else []
            )
            commodity_costs = (
                [
                    {
                        "name": "commodity_costs",
                        "data": model.commodity_costs,
                        "unit": self.flex_context["shared_currency_unit"],
                    },
                ]
                if getattr(model, "commodity_costs", None)
                and (
                    len(model.commodity_costs) > 1
                    or set(model.commodity_costs.keys()) != {"electricity"}
                )
                else []
            )
            soc_schedules = [
                {
                    "name": "state_of_charge",
                    "data": soc,
                    "sensor": sensor,
                    "unit": sensor.unit,
                }
                for sensor, soc in soc_schedule.items()
            ]
            # Determine which sensors are consumption vs. production output sensors
            group_models_for_output = getattr(self, "_group_models", None) or {}
            consumption_output_sensors = {
                flex_model_d["consumption"]["sensor"]
                for flex_model_d in list(flex_model_for_soc)
                + list(group_models_for_output.values())
                if isinstance(flex_model_d.get("consumption"), dict)
                and "sensor" in flex_model_d["consumption"]
            }
            consumption_production_schedules = [
                {
                    "name": (
                        "consumption_schedule"
                        if sensor in consumption_output_sensors
                        else "production_schedule"
                    ),
                    "data": data,
                    "sensor": sensor,
                    "unit": sensor.unit,
                }
                for sensor, data in consumption_production_schedule.items()
            ]
            scheduling_result = [
                {
                    "name": SCHEDULING_RESULT_KEY,
                    "data": SchedulingJobResult(
                        unresolved=unresolved,
                        resolved=resolved,
                    ),
                }
            ]
            reaction_rules = []
            if self.include_reaction:
                reaction_rules = self._compute_reaction_rules(
                    sensors=sensors,
                    ems_schedule=ems_schedule,
                    device_constraints=device_constraints,
                    ems_constraints=ems_constraints,
                    commitments=commitments,
                    initial_stock=initial_stock,
                    resolution=resolution,
                )
            # Reaction rules name a device's sensor but are not saved to it (they go into the job meta),
            # so they stay out of the per-sensor deduplication.
            return (
                self._deduplicate_outputs(
                    storage_schedules
                    + commitment_costs
                    + commodity_costs
                    + stock_values
                    + soc_schedules
                    + consumption_production_schedules
                    + scheduling_result
                )
                + reaction_rules
            )
        else:
            return storage_schedule[sensors[0]]

    @staticmethod
    def _deduplicate_outputs(outputs: list[dict]) -> list[dict]:
        """Safety net: never let one sensor appear in multiple outputs.

        All outputs are saved with identical belief coordinates in the same
        scheduling-job transaction, so a duplicate sensor is guaranteed to
        violate the timed_belief primary key and fail the whole job.
        Keep the first entry for a sensor and drop (with a warning) any later one.
        """
        seen_sensor_ids: set[int] = set()
        deduplicated_outputs = []
        for output in outputs:
            output_sensor = output.get("sensor")
            if output_sensor is not None:
                if output_sensor.id in seen_sensor_ids:
                    current_app.logger.warning(
                        f"Dropping duplicate '{output.get('name')}' output for {output_sensor}: "
                        f"another output already saves a schedule to this sensor."
                    )
                    continue
                seen_sensor_ids.add(output_sensor.id)
            deduplicated_outputs.append(output)
        return deduplicated_outputs


def create_constraint_violations_message(constraint_violations: list) -> str:
    """Create a human-readable message with the constraint_violations.

    :param constraint_violations:   List with the constraint violations.
    :returns:                       Human-readable message.
    """
    message = ""

    for c in constraint_violations:
        message += f"t={c['dt']} | {c['violation']}\n"

    if len(message) > 1:
        message = message[:-1]

    return message


def build_device_soc_values(
    soc_values: ur.Quantity | list[dict[str, datetime | float]] | pd.Series | None,
    soc_at_start: float,
    start_of_schedule: datetime,
    end_of_schedule: datetime,
    resolution: timedelta,
) -> pd.Series:
    """
    Utility function to create a Pandas series from SOC values we got from the flex-model.

    Should set NaN anywhere where there is no target.

    SOC values should be indexed by their due date. For example, for quarter-hourly targets from 5 to 6 AM:
    >>> df = pd.Series(data=[1, 1.5, 2, 2.5, 3], index=pd.date_range(pd.Timestamp("2010-01-01T05"), pd.Timestamp("2010-01-01T06"), freq=pd.Timedelta("PT15M"), inclusive="both"))
    >>> print(df)
    2010-01-01 05:00:00    1.0
    2010-01-01 05:15:00    1.5
    2010-01-01 05:30:00    2.0
    2010-01-01 05:45:00    2.5
    2010-01-01 06:00:00    3.0
    Freq: 15min, dtype: float64

    TODO: this function could become the deserialization method of a new TimedEventSchema (targets, plural), which wraps TimedEventSchema.

    """
    if isinstance(soc_values, pd.Series):  # some tests prepare it this way
        device_values = soc_values
    elif isinstance(soc_values, ur.Quantity):
        device_values = initialize_series(
            soc_values.magnitude,
            start=start_of_schedule,
            end=end_of_schedule,
            resolution=resolution,
            inclusive="right",  # note that target values are indexed by their due date (i.e. inclusive="right")
        )
    elif soc_values is None:
        device_values = initialize_series(
            np.nan,
            start=start_of_schedule,
            end=end_of_schedule,
            resolution=resolution,
            inclusive="right",  # note that target values are indexed by their due date (i.e. inclusive="right")
        )
    else:
        device_values = initialize_series(
            np.nan,
            start=start_of_schedule,
            end=end_of_schedule,
            resolution=resolution,
            inclusive="right",  # note that target values are indexed by their due date (i.e. inclusive="right")
        )

        max_server_horizon = get_max_planning_horizon(resolution)
        disregarded_periods: list[tuple[datetime, datetime]] = []
        for soc_value in soc_values:
            soc = soc_value["value"]
            if isinstance(soc, ur.Quantity):
                soc = soc.magnitude
            # convert timezone, otherwise DST would be problematic
            soc_constraint_start = soc_value["start"].astimezone(
                device_values.index.tzinfo
            )
            soc_constraint_end = soc_value["end"].astimezone(device_values.index.tzinfo)
            if soc_constraint_end > end_of_schedule:
                # Skip too-far-into-the-future target
                disregarded_periods += [(soc_constraint_start, soc_constraint_end)]
                if soc_constraint_start <= end_of_schedule:
                    device_values.loc[soc_constraint_start:end_of_schedule] = soc
                continue

            if (
                soc_constraint_start == soc_constraint_end
                and soc_constraint_start not in device_values.index
            ):
                # Point-like events between scheduling ticks match no index entry.
                # This can happen when off-tick projection is disabled through the
                # sensor's floor_datetimes_to_resolution attribute.
                current_app.logger.warning(
                    f"Disregarding off-tick SoC constraint at {soc_constraint_start} "
                    f"(value: {soc}): it does not fall on the scheduling ticks and "
                    f"off-tick projection is disabled for this sensor."
                )
                continue

            device_values.loc[soc_constraint_start:soc_constraint_end] = soc

        if not disregarded_periods:
            pass
        elif len(disregarded_periods) == 1:
            soc_constraint_start, soc_constraint_end = disregarded_periods[0]
            if soc_constraint_start == soc_constraint_end:
                current_app.logger.warning(
                    f"Disregarding target datetime {soc_constraint_end}, because it exceeds {end_of_schedule}. Maximum scheduling horizon is {max_server_horizon}."
                )
            else:
                current_app.logger.warning(
                    f"Disregarding target datetimes that exceed {end_of_schedule} (within the window {soc_constraint_start} until {soc_constraint_end}). Maximum scheduling horizon is {max_server_horizon}."
                )
        else:
            soc_constraint_starts, soc_constraint_ends = zip(*disregarded_periods)
            current_app.logger.warning(
                f"Disregarding target datetimes that exceed {end_of_schedule} (within the window {min(soc_constraint_starts)} until {max(soc_constraint_ends)} spanning {len(disregarded_periods)} targets). Maximum scheduling horizon is {max_server_horizon}."
            )

        # soc_values are at the end of each time slot, while prices are indexed by the start of each time slot
        device_values = device_values[start_of_schedule + resolution : end_of_schedule]

    device_values = device_values.tz_convert("UTC")

    # shift "equals" constraint for target SOC by one resolution (the target defines a state at a certain time,
    # while the "equals" constraint defines what the total stock should be at the end of a time slot,
    # where the time slot is indexed by its starting time)
    device_values = device_values.shift(-1, freq=resolution).values * (
        timedelta(hours=1) / resolution
    ) - soc_at_start * (timedelta(hours=1) / resolution)

    return device_values


def default_soc_min(stock_model: dict) -> float | None:
    """Return the lower SoC bound to assume for a stock whose flex-model sets no ``soc-min``.

    An energy stock cannot hold less than nothing, so its default lower bound is 0.
    That reasoning only holds for energy (and shares of a capacity):
    once fill levels may come in other units (see issue #2847), such as degrees Celsius for a freezer,
    0 is no longer a physical boundary, and this function should return ``None`` for those units.
    For now, all stocks are converted to MWh, so the default is always 0.

    :param stock_model: The deserialized flex-model entry that holds the stock's SoC parameters.
    :returns:           The default lower bound in the stock's unit (currently MWh), or ``None`` for no lower bound.
    """
    return 0.0


def add_storage_constraints(
    start: datetime,
    end: datetime,
    resolution: timedelta,
    soc_at_start: float,
    soc_targets: list[dict[str, datetime | float]] | pd.Series | None,
    soc_maxima: list[dict[str, datetime | float]] | pd.Series | None,
    soc_minima: list[dict[str, datetime | float]] | pd.Series | None,
    soc_max: float | None,
    soc_min: float | None,
) -> pd.DataFrame:
    """Collect all constraints for a given storage device in a DataFrame that the device_scheduler can interpret.

    :param start:                       Start of the schedule.
    :param end:                         End of the schedule.
    :param resolution:                  Timedelta used to resample the constraints to the resolution of the schedule.
    :param soc_at_start:                State of charge at the start time.
    :param soc_targets:                 Exact targets for the state of charge at each time.
    :param soc_maxima:                  Maximum state of charge at each time.
    :param soc_minima:                  Minimum state of charge at each time.
    :param soc_max:                     Maximum state of charge at all times, if configured.
    :param soc_min:                     Minimum state of charge at all times, if configured.
    :returns:                           Constraints (StorageScheduler.COLUMNS) for a storage device, at each time step (index).
                                        See device_scheduler for possible column names.
    """

    # create empty storage device constraints dataframe
    storage_device_constraints = initialize_df(
        StorageScheduler.COLUMNS, start, end, resolution
    )

    if soc_targets is not None:
        # make an equality series with the SOC targets set in the flex model
        # storage_device_constraints refers to the flexible device we are scheduling
        storage_device_constraints["equals"] = build_device_soc_values(
            soc_targets, soc_at_start, start, end, resolution
        )

    soc_min_change = (
        (soc_min - soc_at_start) * timedelta(hours=1) / resolution
        if soc_min is not None
        else None
    )
    soc_max_change = (
        (soc_max - soc_at_start) * timedelta(hours=1) / resolution
        if soc_max is not None
        else None
    )

    if soc_minima is not None:
        storage_device_constraints["min"] = build_device_soc_values(
            soc_minima,
            soc_at_start,
            start,
            end,
            resolution,
        )

    storage_device_constraints["min"] = storage_device_constraints["min"].astype(float)
    if soc_min_change is not None:
        storage_device_constraints["min"] = storage_device_constraints["min"].fillna(
            soc_min_change
        )

    if soc_maxima is not None:
        storage_device_constraints["max"] = build_device_soc_values(
            soc_maxima,
            soc_at_start,
            start,
            end,
            resolution,
        )

    storage_device_constraints["max"] = storage_device_constraints["max"].astype(float)
    if soc_max_change is not None:
        storage_device_constraints["max"] = storage_device_constraints["max"].fillna(
            soc_max_change
        )

    # Limit max and min to the constant bounds that are configured.
    storage_device_constraints["min"] = (
        storage_device_constraints["min"].clip(
            lower=soc_min_change, upper=soc_max_change
        )
        if soc_min_change is not None
        else storage_device_constraints["min"].clip(upper=soc_max_change)
    )
    storage_device_constraints["max"] = storage_device_constraints["max"].clip(
        lower=soc_min_change, upper=soc_max_change
    )

    return storage_device_constraints


def report_commitment_costs_by_name(commitments, costs) -> dict[str, float]:
    """Key commitment costs by commitment name.

    Costs of same-named commitments of the same provenance are summed (e.g. one
    custom commitment bound per device). A custom commitment whose name collides
    with a scheduler-internal one is reported under "<name> (custom)" instead,
    to keep both cost entries readable.
    """
    scheduler_commitment_names = {
        c.name for c in commitments if c.provenance == "scheduler"
    }
    costs_by_name: dict[str, float] = {}
    colliding_names = set()
    for c, cost in zip(commitments, costs):
        key = c.name
        if c.provenance == "custom" and key in scheduler_commitment_names:
            key = f"{c.name} (custom)"
            colliding_names.add(c.name)
        if c.provenance == "scheduler" and c.name == STOCK_VALUE_NAME:
            cost -= value_of_unchanged_stock(c)
        costs_by_name[key] = costs_by_name.get(key, 0) + cost
    # Warn once per colliding name (custom commitments are bound per device).
    for name in sorted(colliding_names):
        current_app.logger.warning(
            f"Custom commitment '{name}' shares its name with a commitment"
            f" the scheduler sets up internally; reporting its costs as"
            f" '{name} (custom)'. Consider renaming the commitment."
        )
    return costs_by_name


def validate_power_constraints(constraints: pd.DataFrame) -> list[dict]:
    """Check that the power constraints of a device are consistent, e.g. derivative min <= derivative max.

    D. Power validation in the same time frame
        D.1) derivative min <= derivative max
        D.2) derivative min <= derivative equals
        D.3) derivative equals <= derivative max

    These checks apply to any device, including devices without a stock, for which the stock-based validation of validate_storage_constraints does not apply.
    Time steps where any involved constraint is unset are skipped.

    :param constraints: dataframe containing the constraints of a device.
    :returns:           List of constraint violations, specifying their time, constraint and violation.
    """
    # get a copy of the constraints to make sure the dataframe doesn't get updated
    _constraints = constraints.copy()

    _constraints = _constraints.rename(
        columns={
            columns_name: columns_name.replace(" ", "_")
            + "(t)"  # replace spaces with underscore and add time index
            for columns_name in _constraints.columns
        }
    )

    return validate_constraints(
        _constraints,
        [
            # 1) derivative min <= derivative max
            ("derivative_min(t)", "<=", "derivative_max(t)"),
            # 2) derivative min <= derivative equals
            ("derivative_min(t)", "<=", "derivative_equals(t)"),
            # 3) derivative equals <= derivative max
            ("derivative_equals(t)", "<=", "derivative_max(t)"),
        ],
    )


def validate_storage_constraints(
    constraints: pd.DataFrame,
    soc_at_start: float,
    soc_min: float | None,
    soc_max: float | None,
    resolution: timedelta,
) -> list[dict]:
    """Check that the storage constraints are fulfilled, e.g min <= equals <= max.

    A. Global validation
        A.1) min >= soc_min
        A.2) max <= soc_max
    B. Validation in the same time frame
        B.1) min <= max
        B.2) min <= equals
        B.3) equals <= max
    C. Validation in different time frames
        C.1) equals(t) - equals(t-1) <= derivative_max(t)
        C.2) derivative_min(t) <= equals(t) - equals(t-1)
        C.3) min(t) - max(t-1) <= derivative_max(t)
        C.4) max(t) - min(t-1) >= derivative_min(t)
        C.5) equals(t) - max(t-1) <= derivative_max(t)
        C.6) derivative_min(t) <= equals(t) - min(t-1)

    :param constraints:         dataframe containing the constraints of a storage device
    :param soc_at_start:        State of charge at the start time.
    :param soc_min:             Minimum state of charge at all times, if configured.
    :param soc_max:             Maximum state of charge at all times, if configured.
    :param resolution:          Constant duration between the start of each time step.
    :returns:                   List of constraint violations, specifying their time, constraint and violation.
    """

    # get a copy of the constraints to make sure the dataframe doesn't get updated
    _constraints = constraints.copy()

    _constraints = _constraints.rename(
        columns={
            columns_name: columns_name.replace(" ", "_")
            + "(t)"  # replace spaces with underscore and add time index
            for columns_name in _constraints.columns
        }
    )

    checks = []

    ########################
    # A. Global validation #
    ########################

    # 1) min >= soc_min
    if soc_min is not None:
        soc_min = (soc_min - soc_at_start) * timedelta(hours=1) / resolution
        _constraints["soc_min(t)"] = soc_min
        checks.append(("soc_min(t)", "<=", "min(t)"))
    else:
        soc_min = np.nan

    # 2) max <= soc_max
    if soc_max is not None:
        soc_max = (soc_max - soc_at_start) * timedelta(hours=1) / resolution
        _constraints["soc_max(t)"] = soc_max
        checks.append(("max(t)", "<=", "soc_max(t)"))
    else:
        soc_max = np.nan

    ########################################
    # B. Validation in the same time frame #
    ########################################

    checks += [
        # 1) min <= max
        ("min(t)", "<=", "max(t)"),
        # 2) min <= equals
        ("min(t)", "<=", "equals(t)"),
        # 3) equals <= max
        ("equals(t)", "<=", "max(t)"),
    ]

    ##########################################
    # C. Validation in different time frames #
    ##########################################

    _constraints["factor_w_wh(t)"] = resolution / timedelta(hours=1)
    _constraints["min(t-1)"] = prepend_series(_constraints["min(t)"], soc_min)
    _constraints["equals(t-1)"] = prepend_series(
        _constraints["equals(t)"], soc_at_start
    )
    _constraints["max(t-1)"] = prepend_series(_constraints["max(t)"], soc_max)

    checks += [
        # 1) equals(t) - equals(t-1) <= derivative_max(t)
        (
            "equals(t) - equals(t-1)",
            "<=",
            "derivative_max(t) * factor_w_wh(t)",
        ),
        # 2) derivative_min(t) <= equals(t) - equals(t-1)
        (
            "derivative_min(t) * factor_w_wh(t)",
            "<=",
            "equals(t) - equals(t-1)",
        ),
        # 3) min(t) - max(t-1) <= derivative_max(t)
        ("min(t) - max(t-1)", "<=", "derivative_max(t) * factor_w_wh(t)"),
        # 4) max(t) - min(t-1) >= derivative_min(t)
        ("derivative_min(t) * factor_w_wh(t)", "<=", "max(t) - min(t-1)"),
        # 5) equals(t) - max(t-1) <= derivative_max(t)
        ("equals(t) - max(t-1)", "<=", "derivative_max(t) * factor_w_wh(t)"),
        # 6) derivative_min(t) <= equals(t) - min(t-1)
        ("derivative_min(t) * factor_w_wh(t)", "<=", "equals(t) - min(t-1)"),
    ]

    return validate_constraints(_constraints, checks)


def get_pattern_match_word(word: str) -> str:
    """Get a regex pattern to match a word

    The conditions to delimit a word are:
      - start of line
      - whitespace
      - end of line
      - word boundary
      - arithmetic operations

    :returns: regex expression
    """

    regex = r"(^|\s|$|\b|\+|\-|\*|\/\|\\)"

    return regex + re.escape(word) + regex


INEQUALITIES = {
    "<=": operator.le,
    "<": operator.lt,
    ">=": operator.ge,
    ">": operator.gt,
    "==": operator.eq,
    "!=": operator.ne,
}


def evaluate_expression(values: dict[str, np.ndarray], expression: str) -> np.ndarray:
    """Evaluate a single column, or the difference or product of two columns.

    Supported expressions are ``column``, ``column - column`` and ``column * column``.
    Operators must be surrounded by spaces, since column names may contain dashes.

    :param values:      Float arrays by column name.
    :param expression:  Expression to evaluate.
    :returns:           Array with the result of the expression.
    """
    for symbol, function in ((" - ", np.subtract), (" * ", np.multiply)):
        if symbol in expression:
            left, right = expression.split(symbol)
            return function(values[left.strip()], values[right.strip()])
    return values[expression.strip()]


def validate_constraints(
    constraints_df: pd.DataFrame,
    constraints: list[tuple[str, str, str]],
    round_to_decimals: int | None = 6,
) -> list[dict]:
    """Validate the feasibility of several constraints on the same dataframe.

    Evaluates the constraints on numpy arrays rather than with pd.eval, which is slow on large dataframes.
    Missing values are treated as 0 when comparing, but time steps where any involved column is missing are not reported.

    :param constraints_df:      DataFrame with the constraints.
    :param constraints:         List of (lhs, inequality, rhs) tuples.
                                Each side is a column name, or the difference (" - ") or product (" * ") of two column names.
    :param round_to_decimals:   Number of decimals to round off to before validating constraints.
    :returns:                   List of constraint violations, specifying their time, constraint and violation.
    """
    float_df = constraints_df.astype(float)
    is_missing = {
        column: float_df[column].isna().to_numpy() for column in float_df.columns
    }
    values = {
        column: float_df[column].fillna(0).to_numpy() for column in float_df.columns
    }

    constraint_violations = []
    for lhs_expression, inequality, rhs_expression in constraints:
        inequality = inequality.strip()
        if inequality not in INEQUALITIES:
            raise ValueError(f"Inequality `{inequality} not supported.")

        lhs = np.round(evaluate_expression(values, lhs_expression), round_to_decimals)
        rhs = np.round(evaluate_expression(values, rhs_expression), round_to_decimals)
        condition_holds = INEQUALITIES[inequality](lhs, rhs)

        constraint_expression = f"{lhs_expression} {inequality} {rhs_expression}"
        columns_involved = [
            column
            for column in constraints_df.columns
            if re.search(get_pattern_match_word(column), constraint_expression)
        ]
        any_missing = np.zeros(len(constraints_df), dtype=bool)
        for column in columns_involved:
            any_missing |= is_missing[column]

        for dt in constraints_df.index[~condition_holds & ~any_missing]:
            value_replaced = constraint_expression
            for column in columns_involved:
                value_replaced = re.sub(
                    get_pattern_match_word(column),
                    f"{column} [{constraints_df.loc[dt, column]}] ",
                    value_replaced,
                )
            constraint_violations.append(
                dict(
                    dt=dt.to_pydatetime(),
                    condition=constraint_expression,
                    violation=value_replaced,
                )
            )

    return constraint_violations


def prepend_series(series: pd.Series, value) -> pd.Series:
    """Prepend a value to a time series

    :param series: series containing the timed values
    :param value: value to place in the first position
    """
    # extend max
    series = series.copy()
    # insert `value` at time `series.index[0] - resolution` which creates a new entry at the end of the series
    series[series.index[0] - series.index.freq] = value
    # sort index to keep the time ordering
    series = series.sort_index()
    return series.shift(1)
