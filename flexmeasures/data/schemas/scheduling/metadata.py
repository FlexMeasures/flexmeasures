"""
These descriptions are used in documentation/features/scheduling.rst and in OpenAPI.
If you need to use a new .rst directive, update make_openapi_compatible accordingly, so it shows up nicely in OpenAPI.
For instance:
- the ``:abbr:`X (Y)``` directive is converted to "X (Y)", as Markdown has no abbreviation tag.
- any footnote references, such as ``[#quantity_field]_``, are stripped
  (these are meant for .rst docs to explain field types, which in OpenAPI is redundant,
  given that each field is already documented as being of an explicit type).
"""

from dataclasses import asdict, dataclass
from typing import Any


@dataclass
class MetaData:
    description: str
    example: Any = None
    examples: Any = None

    def to_dict(self):
        """Do not include empty fields."""
        d = asdict(self)
        return {k: v for k, v in d.items() if v is not None}


# FLEX-CONTEXT


COMMODITY_FLEX_CONTEXT = MetaData(
    description="""Commodity to which this part of the flex-context applies.
Defaults to ``"electricity"``.
""",
    examples=["electricity", "gas"],
)
INFLEXIBLE_DEVICE_SENSORS = MetaData(
    description="""[Deprecated field] Power sensors representing devices that are relevant, but not flexible in the timing of their demand/supply.
To avoid using the field, use ``inflexible-consumption`` and/or ``inflexible-production`` instead, which make clear the sign convention.
For this field, each sensor's sign convention is determined by its ``consumption_is_positive`` attribute (default: false, i.e. production-positive).
Must be a list of integers.
""",
    example=[3, 4],
)
INFLEXIBLE_CONSUMPTION = MetaData(
    description="""Power (or energy) sensors representing loads that are relevant, but not flexible in the timing of their demand.
For example, a sensor recording the power of a base load that is connected behind the main meter, and whose consumption falls under the same contract as the flexible device(s) being scheduled.
Their power demand cannot be adjusted but still matters for finding the best schedule for other devices.

The sign convention is determined by the key name: positive values denote consumption.
Sensors that explicitly record consumption as negative values (``consumption_is_positive`` attribute set to false) are rejected here; list them under ``inflexible-production`` instead.

Each entry is a sensor reference, optionally with source filters. In the flex-context this is a list of such references (site-level base load); in a flex-model entry it is a single reference, so that an inflexible device modelled as its own asset can join a ``group`` like any other member.
""",
    example=[{"sensor": 3}, {"sensor": 4}],
)
INFLEXIBLE_PRODUCTION = MetaData(
    description="""Power (or energy) sensors representing generators that are relevant, but not flexible in the timing of their supply.
For example, a sensor recording rooftop solar power that is connected behind the main meter, and whose production falls under the same contract as the flexible device(s) being scheduled.
Their power supply cannot be adjusted but still matters for finding the best schedule for other devices.

The sign convention is determined by the key name: positive values denote production (the FlexMeasures default).
Sensors that explicitly record production as negative values (``consumption_is_positive`` attribute set to true) are rejected here; list them under ``inflexible-consumption`` instead.

Each entry is a sensor reference, optionally with source filters. In the flex-context this is a list of such references (site-level base generation); in a flex-model entry it is a single reference, so that an inflexible device modelled as its own asset can join a ``group`` like any other member.
""",
    example=[{"sensor": 3}, {"sensor": 4}],
)
AGGREGATE_POWER = MetaData(
    description="""[Deprecated field] Sensor used to record the aggregate power schedule of all flexible and inflexible devices involved when scheduling this asset.
To avoid using the field, use ``aggregate-consumption`` or ``aggregate-production`` instead, which make clear the sign convention.
""",
    example={"sensor": 9},
)
AGGREGATE_CONSUMPTION = MetaData(
    description="""Sensor used to record the aggregate consumption schedule of all flexible and inflexible devices involved when scheduling this asset.

The sign convention is determined by the key name, and is stored on the sensor itself using the ``consumption_is_positive`` attribute.

Depending on which output sensors are defined:

- **Only** ``aggregate-consumption`` **defined**: the full aggregate power schedule is stored on this sensor using the
  consumption-positive sign convention (consumption positive, production negative).
- **Only** ``aggregate-production`` **defined**: the full aggregate power schedule is stored on the aggregate-production sensor
  with the production-positive convention (production positive, consumption negative).
- **Both defined**: only the non-negative part of the aggregate schedule is stored on this sensor (zero for
  time steps with net production), and only the non-positive part (sign-flipped) is stored on the
  aggregate-production sensor.
""",
    example={"sensor": 10},
)
AGGREGATE_PRODUCTION = MetaData(
    description="""Sensor used to record the aggregate production schedule of all flexible and inflexible devices involved when scheduling this asset.

The sign convention is determined by the key name, and is stored on the sensor itself using the ``consumption_is_positive`` attribute.

See the ``aggregate-consumption`` field for the full description of the split logic when both sensors are defined.
""",
    example={"sensor": 11},
)
COMMITMENTS = MetaData(
    description="""Prior commitments. Each commitment needs a ``name`` and a ``baseline``, plus at least one deviation price (``up-price`` and/or ``down-price``); its ``commodity`` defaults to electricity.
To penalise falling short of the baseline, give a negative ``down-price``: a positive one rewards it.
You can find more information in :ref:`commitments`.
""",
    example=[
        {
            "name": "capacity contract",
            "baseline": "100 kW",
            "up-price": {"sensor": 5},
        }
    ],
)
CONSUMPTION_PRICE = MetaData(
    description="The commodity price (e.g. electricity price) applied to the site's aggregate consumption. Can be (a sensor recording) market prices, but also CO₂ intensity—whatever fits your optimization problem. [#old_consumption_price_field]_",
    examples=[{"sensor": 5}, "0.29 EUR/kWh"],
)
PRODUCTION_PRICE = MetaData(
    description="The commodity price (e.g. electricity price) applied to the site's aggregate production. Can be (a sensor recording) market prices, but also CO₂ intensity—whatever fits your optimization problem, as long as the unit matches the ``consumption-price`` unit. [#old_production_price_field]_",
    example="0.12 EUR/kWh",
)
SITE_POWER_CAPACITY = MetaData(
    description="""Maximum achievable power at the site's grid connection point, in either direction.
Becomes a hard constraint in the optimization problem, which is especially suitable for physical limitations. [#asymmetric]_ [#minimum_capacity_overlap]_
""",
    example="45kVA",
)
SITE_CONSUMPTION_CAPACITY = MetaData(
    description="""Maximum consumption power at the site's grid connection point.
If ``site-power-capacity`` is defined, the minimum between the ``site-power-capacity`` and ``site-consumption-capacity`` will be used. [#consumption]_
If a ``site-consumption-breach-price`` is defined, the ``site-consumption-capacity`` becomes a soft constraint in the optimization problem.
Otherwise, it becomes a hard constraint. [#minimum_capacity_overlap]_
""",
    example="45kW",
)
SITE_PRODUCTION_CAPACITY = MetaData(
    description="""Maximum production power at the site's grid connection point.
If ``site-power-capacity`` is defined, the minimum between the ``site-power-capacity`` and ``site-production-capacity`` will be used. [#production]_
If a ``site-production-breach-price`` is defined, the ``site-production-capacity`` becomes a soft constraint in the optimization problem.
Otherwise, it becomes a hard constraint. [#minimum_capacity_overlap]_
""",
    example="0kW",
)
SITE_PEAK_CONSUMPTION = MetaData(
    description="""The site's previously achieved achieved peak consumption.
This value forms the baseline for new peak charges, since any peaks up to this level represent sunk costs.
Defaults to 0 kW.
""",
    example={"sensor": 7},
)
SITE_PEAK_CONSUMPTION_PRICE = MetaData(
    description="""Per-kW price applied to any consumption that exceeds the site's previously achieved peak consumption.
This price reflects the cost of increasing the site’s peak further and is used by the scheduler to motivate peak shaving.
It must use the same currency as the other price settings and cannot be negative.
For large connections, this price is usually stated explicitly on the tariff sheets of their network operator. [#penalty_field]_
""",
    example="260 EUR/MW",
)
SITE_PEAK_PRODUCTION = MetaData(
    description="""The site's previously achieved achieved peak production.
This value forms the baseline for new peak charges, since any peaks up to this level represent sunk costs.
Defaults to 0 kW.
""",
    example={"sensor": 8},
)
SITE_PEAK_PRODUCTION_PRICE = MetaData(
    description="""Per-kW price applied to any production that exceeds the site's previously achieved peak production.
This price reflects the cost of increasing the site’s peak further and is used by the scheduler to motivate peak shaving.
It must use the same currency as the other price settings and cannot be negative.
For large connections, this price is usually stated explicitly on the tariff sheets of their network operator. [#penalty_field]_
""",
    example="260 EUR/MW",
)
SOC_MINIMA_BREACH_PRICE = MetaData(
    description="""This **penalty value** is used to discourage the violation of ``soc-minima`` constraints in the flex-model, which the scheduler will attempt to minimize.
Together with ``soc-maxima-breach-price``, it also prices ``soc-targets``: falling short of a target is priced like a ``soc-minima`` breach.
It must use the same currency as the other price settings and cannot be negative.
While it's an internal nudge to steer the scheduler—and doesn't represent a real-life cost—it should still be chosen in proportion to the actual energy prices at your site.
If it's too high, it will overly dominate other constraints; if it's too low, it will have no effect.
Without this value, the soc-minima become hard constraints, which means that any infeasible state-of-charge minima would prevent a complete schedule from being computed.
The same goes for the soc-targets, which need both breach prices to become soft. [#penalty_field]_ [#breach_field]_
""",
    example="120 EUR/kWh",
)
SOC_MAXIMA_BREACH_PRICE = MetaData(
    description="""This **penalty value** is used to discourage the violation of ``soc-maxima`` constraints in the flex-model, which the scheduler will attempt to minimize.
Together with ``soc-minima-breach-price``, it also prices ``soc-targets``: overshooting a target is priced like a ``soc-maxima`` breach.
It must use the same currency as the other price settings and cannot be negative.
While it's an **internal nudge** to steer the scheduler—and doesn't represent a real-life cost—it should still be chosen in proportion to the actual energy prices at your site.
If it's too high, it will overly dominate other constraints; if it's too low, it will have no effect.
Without this value, the soc-maxima become hard constraints, which means that any infeasible state-of-charge maxima would prevent a complete schedule from being computed.
The same goes for the soc-targets, which need both breach prices to become soft. [#penalty_field]_ [#breach_field]_
""",
    example="120 EUR/kWh",
)
PRIORITIES = MetaData(
    description="""Breach prices per priority, overriding the ``soc-minima-breach-price`` and ``soc-maxima-breach-price`` for the devices that name that priority in their flex-model (see the flex-model's ``priority`` field).
Each entry names a ``priority`` and sets one or both of the SoC breach prices; a breach price an entry leaves out falls back to the one set in the same context.
In a multi-commodity flex-context, each commodity context lists the priorities of its own devices.
Use this to decide who gives way when not all SoC constraints can be met.
For example, give the EVs of one fleet a lower ``soc-minima-breach-price``, so an unavoidable shortfall lands on them first, or rank individual EVs with slightly different prices, so a shortfall lands on one EV rather than being spread over several.
Devices that share a priority are priced alike, so how a shortfall is divided among them is not defined: it may land on any one of them, or be spread over several, and is not guaranteed to be fair.
Priority names must be unique, and the prices must use the same currency as the other price settings.
""",
    example=[
        {"priority": "high", "soc-minima-breach-price": "1500 EUR/kWh"},
        {"priority": "low", "soc-minima-breach-price": "900 EUR/kWh"},
    ],
)
SOC_DELTA_BREACH_PRICE = MetaData(
    description="""This **penalty value** lets the scheduler leave part of the forecast ``soc-usage`` or ``soc-gain`` in the flex-model unapplied, priced per unit of energy left out.
Such forecasts can outrun what a device is able to deliver, for example when a heat demand forecast exceeds what a heat pump can supply.
Applying them in full would then push the state of charge past ``soc-min`` or ``soc-max``, which are hard constraints, so no schedule could be computed at all.
With this price, the scheduler can instead leave forecast usage unserved, or forecast gain unabsorbed, but never more than was forecast, so it cannot create energy.
The state-of-charge schedule then shows the stock the plan expects, and the scheduler logs a warning stating how much it left out.
It must use the same currency as the other price settings and cannot be negative.
Like the other breach prices, it is an internal nudge rather than a real-life cost.
It is meant as a last resort, so it should be well above the ``soc-minima-breach-price`` and ``soc-maxima-breach-price``.
Note that those breaches are also priced per hour of breach, so a breach lasting long enough costs more than leaving the same energy out.
With the default prices, that only happens for breaches lasting more than about two days.
Without this value, the forecast ``soc-usage`` and ``soc-gain`` are applied in full. [#penalty_field]_
""",
    example="50000 EUR/kWh",
)
CONSUMPTION_BREACH_PRICE = MetaData(
    description="""This **penalty value** is used to discourage the violation of the ``consumption-capacity`` constraint in the flex-model.
It effectively treats the capacity as a **soft constraint**, allowing the scheduler to exceed it when necessary but with a high cost.
The scheduler will attempt to minimize this cost.
It must use the same currency as the other price settings and cannot be negative. [#penalty_field]_ [#breach_field]_
""",
    example="10 EUR/kW",
)
PRODUCTION_BREACH_PRICE = MetaData(
    description="""This **penalty value** is used to discourage the violation of the ``production-capacity`` constraint in the flex-model.
It effectively treats the capacity as a **soft constraint**, allowing the scheduler to exceed it when necessary but with a high cost.
The scheduler will attempt to minimize this cost.
It must use the same currency as the other price settings and cannot be negative. [#penalty_field]_ [#breach_field]_
""",
    example="10 EUR/kW",
)
RELAX_CONSTRAINTS = MetaData(
    description="""If True (the default), several constraints are relaxed by setting default breach prices within the optimization problem, leading to the default priority:

1. Avoid leaving forecast SoC usage/gain unapplied (over a SoC minima/maxima breach lasting up to about two days).
2. Avoid breaching the site consumption/production capacity.
3. Avoid not meeting SoC minima/maxima.

The specific ``relax-soc-constraints`` and ``relax-site-capacity-constraints`` flags follow this flag unless they are set explicitly, in which case they take precedence.
The device ``consumption-capacity`` and ``production-capacity`` are deliberately not covered; see ``relax-capacity-constraints``.

For tighter control over prices and priorities, the breach prices can also be set explicitly (the relevant fields have ``breach-price`` in their name).
""",
    example=True,
)
RELAX_SOC_CONSTRAINTS = MetaData(
    description="Whether to soften SoC minima/maxima with default breach prices, and to let the scheduler leave forecast SoC usage/gain unapplied at a default breach price. If not set, ``relax-constraints`` decides (so they are relaxed by default); an explicit value here takes precedence.",
    example=True,
)
RELAX_CAPACITY_CONSTRAINTS = MetaData(
    description="If True, softens the device consumption/production capacities with default breach prices. Deliberately not covered by ``relax-constraints``: a directional device capacity may state a physical impossibility (a heat pump that cannot produce) rather than an economic limit, so softening it has to name the thing being softened.",
    example=True,
)
RELAX_SITE_CAPACITY_CONSTRAINTS = MetaData(
    description="Whether to soften the site consumption/production capacities with default breach prices. If not set, ``relax-constraints`` decides (so they are relaxed by default); an explicit value here takes precedence.",
    example=True,
)
SITE_CONSUMPTION_BREACH_PRICE = MetaData(
    description="""This **penalty value** is used to discourage the violation of the ``site-consumption-capacity`` constraint in the flex-context.
It effectively treats the capacity as a **soft constraint**, allowing the scheduler to exceed it when necessary but with a high cost.
The scheduler will attempt to minimize this cost.
It must use the same currency as the other price settings and cannot be negative.
The field may define (a sensor recording) contractual penalties, or a theoretical penalty influencing how badly breaches should be avoided. [#penalty_field]_ [#breach_field]_
""",
    example="1000 EUR/kW",
)
SITE_PRODUCTION_BREACH_PRICE = MetaData(
    description="""This **penalty value** is used to discourage the violation of the ``site-production-capacity`` constraint in the flex-context.
It effectively treats the capacity as a **soft constraint**, allowing the scheduler to exceed it when necessary but with a high cost.
The scheduler will attempt to minimize this cost.
It must use the same currency as the other price settings and cannot be negative.
The field may define (a sensor recording) contractual penalties, or a theoretical penalty influencing how badly breaches should be avoided. [#penalty_field]_ [#breach_field]_"
""",
    example="1000 EUR/kW",
)


# FLEX-MODEL

COMMODITY_FLEX_MODEL = MetaData(
    description="""Commodity on which this device acts.
Defaults to ``"electricity"``.
""",
    examples=["electricity", "gas"],
)
COUPLING = MetaData(
    description="""Name of the coupling group this device belongs to.
Devices sharing the same coupling name are constrained to have proportionally related power flows, via a hard equality constraint.
Use this to model a device that converts one commodity into another, by describing each of its commodity ports as a separate device.
For example, a combined heat and power (CHP) unit is described as a gas input device, a heat output device and an electricity output device, all sharing one coupling name.
Use together with ``coupling-coefficient`` to set the flow ratios.
""",
    example="chp",
)
COUPLING_COEFFICIENT = MetaData(
    description="""Positive coupling magnitude for this device within its coupling group.
The scheduler couples the power flows of all devices in the group: each device's power is its coupling coefficient times the group's common flow level.
The flow direction of each device is inferred from which directional capacity is set: a device given only a ``production-capacity`` is an output (producing) device, and a device given only a ``consumption-capacity`` is an input (consuming) device.
The unspecified direction is assumed to be zero (mirroring how a missing directional site capacity defaults to zero), so there is no need to set the opposite direction to a fixed 0 (though setting it explicitly still works).
For example, a CHP unit with 50% thermal and 30% electrical efficiency uses a gas input device (coefficient 1), a heat output device (coefficient 0.5) and an electricity output device (coefficient 0.3).
Defaults to 1.
""",
    example=0.5,
)
CONSUMPTION = MetaData(
    description="""Sensor used to record the scheduled power as seen from a consumption perspective.

The sign convention is determined by the key name, and is stored on the sensor itself using the ``consumption_is_positive`` attribute.

Depending on which output sensors are defined:

- **Only** ``consumption`` **defined**: the full power schedule is stored on this sensor using the
  consumption-positive sign convention (consumption positive, production negative).
- **Only** ``production`` **defined**: the full power schedule is stored on the production sensor
  with the production-positive convention (production positive, consumption negative).
- **Both defined**: only the non-negative part of the schedule is stored on this sensor (zero for
  time steps with net production), and only the non-positive part (sign-flipped) is stored on the
  production sensor.
""",
    example={"sensor": 14},
)
PRODUCTION = MetaData(
    description="""Sensor used to record the scheduled power as seen from a production perspective.

The sign convention is determined by the key name, and is stored on the sensor itself using the ``consumption_is_positive`` attribute.

See the ``consumption`` field for the full description of the split logic when both sensors are defined.
""",
    example={"sensor": 15},
)
STATE_OF_CHARGE = MetaData(
    description="Sensor used to record the scheduled state of charge. If ``soc-at-start`` is omitted, FlexMeasures will also use this field to infer the starting state of charge. For this use case, the field may also contain a time series specification instead. When a sensor is used, its unit may be an energy unit (e.g. MWh or kWh) or a percentage (%). For sensors with a % unit, the ``soc-max`` flex-model field must be set to a non-zero value to allow converting between the energy-based schedule and a percentage. Also, the state-of-charge sensor's resolution should be instantaneous (i.e. `PT0M`).",
    example={"sensor": 12},
)
SOC_AT_START = MetaData(
    description="""The (estimated) state of charge at the beginning of the schedule (for storage devices, this defaults to 0).
Usually added to each scheduling request. [#quantity_field]_
""",
    example="3.1 kWh",
)
SOC_UNIT = MetaData(
    description="""[Deprecated field] The unit used to interpret any SoC related flex-model value that does not mention a unit itself (only applies to numeric values, so not to string values).
To avoid using this field, mention the unit in each field explicitly (for instance, ``"3.1 kWh"`` rather than ``3.1``).
Only kWh and MWh are allowed.
""",
    example="kWh",
)
SOC_MIN = MetaData(
    description="""A constant and non-negotiable lower boundary for all SoC values in the schedule.
If omitted, it defaults to 0 for storage whose state of charge is known and measured in energy units (kWh, MWh), since an energy stock cannot hold less than nothing.
If used, this is regarded as an unsurpassable physical limitation.
To set softer boundaries, use the ``soc-minima`` flex-model field instead together with the ``soc-minima-breach-price`` field in the flex-context. [#quantity_field]_
""",
    example="2.5 kWh",
)
SOC_MAX = MetaData(
    description="""A constant and non-negotiable upper boundary for all values in the schedule (for storage devices, this defaults to max soc-target, if that is provided).
If omitted, no upper boundary is applied.
If used, this is regarded as an unsurpassable physical limitation.
To set softer boundaries, use the ``soc-maxima`` flex-model field instead together with the ``soc-maxima-breach-price`` field in the flex-context. [#quantity_field]_
""",
    example="7 kWh",
)
SOC_MINIMA = MetaData(
    description="""Set points that form lower boundaries, e.g. to target a full car battery in the morning.
Soft constraints by default (see ``relax-soc-constraints``). [#soft_by_default]_ [#maximum_overlap]_
Both single points in time and ranges are possible, see example. [#projecting_scheduling_constraints]_""",
    example=[
        {"datetime": "2024-02-05T08:00:00+01:00", "value": "8.2 kWh"},
        {
            "value": "51 kWh",
            "start": "2024-02-05T12:00:00+01:00",
            "end": "2024-02-05T13:30:00+01:00",
        },
    ],
)
SOC_MAXIMA = MetaData(
    description="""Set points that form upper boundaries at certain times, e.g. to target an empty heat buffer before a maintenance window.
Soft constraints by default (see ``relax-soc-constraints``). [#soft_by_default]_ [#minimum_overlap]_ [#projecting_scheduling_constraints]_""",
    example=[
        {
            "value": "51 kWh",
            "start": "2024-02-05T12:00:00+01:00",
            "end": "2024-02-05T13:30:00+01:00",
        }
    ],
)
SOC_TARGETS = MetaData(
    description="""
Exact set point(s) of the storage's state of charge that the scheduler needs to realize.
A target is two-sided, so if both a ``soc-minima-breach-price`` and a ``soc-maxima-breach-price`` are defined, the ``soc-targets`` become soft constraints in the optimization problem.
Falling short of a target is then priced like a ``soc-minima`` breach, and overshooting it like a ``soc-maxima`` breach.
Otherwise, they become hard constraints, which means that any infeasible state-of-charge targets would prevent a complete schedule from being computed. [#projecting_scheduling_constraints]_
""",
    example=[{"datetime": "2024-02-05T08:00:00+01:00", "value": "3.2 kWh"}],
)
SOC_GAIN = MetaData(
    description="""SoC gain per time step, e.g. from a secondary energy source. Useful if energy is inserted by an external process (in-flow).
This field allows setting multiple components, either fixed or dynamic, which add up to an aggregated gain.
This field represents an energy flow (for instance, in kW) rather than saying something about an (allowed) energy state (for instance, in kWh).
The SoC gain is unaffected by the charging efficiency.
If the scheduler cannot apply it in full without crossing ``soc-min`` or ``soc-max``, it may leave part of it out, at the ``soc-delta-breach-price`` in the flex-context.
""",
    example=["100 Wh/h", {"sensor": 34}],
)
SOC_USAGE = MetaData(
    description="""SoC drain per time step, e.g. from a load or heat sink.
Useful if energy is extracted by an external process or there are dissipating losses (out-flow).
This field allows setting multiple components, either fixed or dynamic, which add up to an aggregated usage.
This field represents an energy flow (for instance, in kW) rather than saying something about an (allowed) energy state (for instance, in kWh).
The SoC drain is unaffected by the discharging efficiency.
If the scheduler cannot apply it in full without crossing ``soc-min`` or ``soc-max``, it may leave part of it out, at the ``soc-delta-breach-price`` in the flex-context.
""",
    example=["100 Wh/h", {"sensor": 23}],
)
ROUNDTRIP_EFFICIENCY = MetaData(
    description="""Below 100%, this represents roundtrip losses (of charging & discharging), usually used for batteries.
Can be a percentage or a ratio in the range [0,1].
Defaults to 100% (no roundtrip loss). [#quantity_field]_
""",
    example="90%",
)
CHARGING_EFFICIENCY = MetaData(
    description="""One-way conversion efficiency from the commodity (e.g. electricity) to the storage's state of charge.
Can be a percentage, a ratio in the range [0,1], or a coefficient of performance (>1).
Defaults to 100% (no conversion loss).
""",
    example=".9",
)
DISCHARGING_EFFICIENCY = MetaData(
    description="""One-way conversion efficiency from the storage's state of charge to the commodity (e.g. electricity).
Defaults to 100% (no conversion loss).""",
    example="90%",
)
STORAGE_EFFICIENCY = MetaData(
    description="""The efficiency of keeping the storage's state of charge at its present level, used to encode losses over time.
As a result, each time step the energy is held longer leads to higher losses.
This setting is crucial to some sorts of energy storage, e.g. thermal buffers.
To give an example, when this setting is at 95% (or 0.95), this means a loss of 5% per time step. Defaults to 100% (no storage loss over time).
Note that the storage efficiency used by the scheduler is applied over each time step equal to the scheduling resolution.
For example, a storage efficiency of 95 percent per (absolute) day, for scheduling a 1-hour resolution sensor, should be passed as a storage efficiency of :math:`0.95^{1/24} = 0.997865`.
Alternatively, to let FlexMeasures handle the conversion for you, record the storage-efficiency on a dedicated sensor (in this example, with a 24-hour event resolution).
Then reference that sensor in the storage-efficiency field.
""",
    example="99.9%",
)
PREFER_CHARGING_SOONER = MetaData(
    description="""Tie-breaking policy to apply if conditions are stable, which signals a preference to charge sooner rather than later (defaults to True).
It also signals a preference to discharge later.
Boolean option only.
""",
    example=True,
)
PREFER_CURTAILING_LATER = MetaData(
    description="""Tie-breaking policy to apply if conditions are stable, which signals a preference to curtail both consumption and production later, whichever is applicable (defaults to True).
Boolean option only.
""",
    example=True,
)
POWER_CAPACITY = MetaData(
    description="""Symmetric device-level power constraint. How much power can be applied to this asset in either direction.
If omitted, the scheduler infers this limit from the greatest of ``consumption-capacity`` and ``production-capacity`` when either is configured, before falling back to ``site-power-capacity``.
When exactly one of ``consumption-capacity`` or ``production-capacity`` is configured to non-zero capacity, the missing opposite capacity defaults to zero. [#minimum_overlap]_""",
    example="50 kVA",
)
CONSUMPTION_CAPACITY = MetaData(
    description="Device-level power constraint on consumption. How much power can be drawn by this asset. [#minimum_overlap]_ [#zero_capacity]_",
    example={"sensor": 56},
)
PRODUCTION_CAPACITY = MetaData(
    description="""Device-level power constraint on production.
How much power can be supplied by this asset.
For :abbr:`PV (photovoltaic solar panels)` curtailment, set this to reference your sensor containing PV power forecasts. [#minimum_overlap]_ [#zero_capacity]_
""",
    example="0 kW",
)
OPERATION_MODES = MetaData(
    description="""Confine the device's power to one of several power ranges at every time step.
Each operation mode declares a ``consumption-range`` (non-negative, positive is consumption) and/or a ``production-range`` (non-negative, positive is production); a mode may use either or both, and combining both (each starting at 0) forms a single band through zero.
This is useful for devices that cannot modulate their power freely, such as a device that is either off or running at some minimum power (or at one fixed power).
Terminology and semantics follow the `operation modes of the S2 standard <https://docs.s2standard.org/model-reference/FRBC/FRBC.OperationMode/>`_.
S2 fixes one sign convention for power (positive is consumption), whereas FM leaves it to the user; an S2 signed power-range therefore maps onto these fields by sign: its non-negative part corresponds to the FM ``consumption-range``, negative S2 power values (production) correspond to the FM ``production-range`` (with their sign flipped to non-negative), and an S2 range spanning zero maps to a combination of both.
A mode may also state its own ``charging-efficiency`` (with a ``consumption-range``) and/or ``discharging-efficiency`` (with a ``production-range``), which then replaces the device's own while the device runs in that mode.
An efficiency that a mode does not state is the device's own.
The device's own also applies, without a warning, at time steps for which the mode's sensor or time series has no value; if the device states no efficiency either, that is 100%.
This suits devices that convert differently per mode, such as a heat pump with a backup heater: ``[{"consumption-range": ["0 kW", "0 kW"]}, {"consumption-range": ["1.2 kW", "1.2 kW"], "charging-efficiency": "350%"}, {"consumption-range": ["4.2 kW", "4.2 kW"], "charging-efficiency": "171%"}]``.
It also helps to approximate a loss that does not scale with power, such as the standby consumption of an inverter, which weighs heavier at low power: split the power range into several modes, each with the efficiency around its middle.
Declaring operation modes introduces binary decision variables into the optimization problem (making it a mixed-integer linear program), which may increase solve times, and more so for modes with their own efficiencies.
""",
    example=[
        {"consumption-range": ["0 W", "0 W"]},
        {"consumption-range": ["883.7 W", "883.7 W"]},
    ],
)
PRIORITY = MetaData(
    description="""Name of the priority this device belongs to.
Its SoC constraints are then priced using the breach prices set for this priority in the flex-context's ``priorities`` field, rather than the flex-context's own ``soc-minima-breach-price`` and ``soc-maxima-breach-price``.
In a multi-commodity flex-context, the priority is looked up in the context of the device's commodity, where the name must be listed in ``priorities``.
Devices that share a priority are priced alike, so no fair division of a shortfall among them is guaranteed.
""",
    example="high",
)
REACT = MetaData(
    description="""Whether this device reacts to deviations at the connection between two schedule triggers (defaults to false).
Setting it to true opts in to the reaction rules: the device's schedule then comes with a per-slot ``reaction``, see :ref:`reaction_rules`.
Devices react in series, in the order of the flex-model.
""",
    example=True,
)
GROUP = MetaData(
    description="""Reference to a group of devices whose aggregate power is constrained. The recommended form identifies the group by the ``asset`` that represents the shared equipment (``{"asset": <id>}``, e.g. a sub-EMS asset in the tree); a power ``sensor`` (``{"sensor": <id>}``) is also accepted - give exactly one of the two.
The referenced asset or sensor should itself get its own flex-model entry defining the group's ``power-capacity`` (hard constraint) and/or ``consumption-capacity``/``production-capacity`` (soft constraints with default breach prices).
When the group is referenced by ``asset``, the group entry defines no power sensor of its own; the group's aggregate power is saved via that entry's own ``consumption`` and/or ``production`` output sensors, following the usual output-sensor conventions.
When the group is referenced by ``sensor``, the group's scheduled aggregate power is saved directly to that group sensor.
A ``share`` says how much of the device's own power counts towards the group, as a fraction (``"1/3"``), a percentage (``"50%"``) or a number (``0.5``); by default, the device counts in full.
A device behind several pieces of equipment that each have a limit of their own, such as the phases of a connection, lists them: ``[{"asset": 7, "share": "1/3"}, {"asset": 8, "share": "1/3"}, {"asset": 9, "share": "1/3"}]`` for a balanced three-phase device.
A device can only belong to several groups if none of these belongs to a group itself, and, if the device sets ``react``, if none of them has a soft constraint.
""",
    example={"asset": 7},
)
