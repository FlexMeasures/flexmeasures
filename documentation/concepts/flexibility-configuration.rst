.. _flexibility_configuration:

Flexibility configuration
=========================

FlexMeasures describes an optimization problem with two complementary parts:
a system-wide :ref:`flex-context <flex_context>` and one or more device-specific
:ref:`flex-models <flex_models_and_schedulers>`. Together they describe what
flexibility is available, what limits it, and what outcome the scheduler should
optimize.

This page defines these concepts independently of how they are configured. They
can be persisted on assets, :ref:`edited in the UI <view_asset-data>`, or supplied
when triggering a schedule through the API, client, or CLI.


.. _describing_flexibility:

Describing flexibility
----------------------

To compute a schedule, FlexMeasures first needs to assess the flexibility state of the system.
This is described by:

- :ref:`The flex-context <flex_context>` ― information about the system as a whole, in order to assess the value of activating flexibility.
- :ref:`Flex-models <flex_models_and_schedulers>`  ― information about the state and possible actions of the flexible device. We will discuss these per scheduled device type.

This information goes beyond the usual time series recorded by an asset's sensors. It can be sent to FlexMeasures through the API when triggering schedule computation.
Also, this information can be persisted on the FlexMeasures data model (in the db), and is editable through the UI (actually, that is design work in progress, currently possible with the flex context).

.. note:: You can also specify the **scheduling resolution** to control how often setpoints can change in the schedule. See :ref:`scheduling_resolution` for details on when and how to use custom resolutions.

Let's dive into the details ― what can you tell FlexMeasures about your optimization problem?


.. _variable_quantities:

Variable quantities
-------------------

Many API fields deal with variable quantities, for example, :ref:`flex-model <flex_models_and_schedulers>` and :ref:`flex-context <flex_context>` fields.
Unless stated otherwise, values of such fields can take one of the following forms:

- A fixed quantity, to describe steady constraints such as a physical power capacity.
  For example:

  .. code-block:: json

     {
         "power-capacity": "15 kW"
     }

- A variable quantity defined at specific moments in time, to describe dynamic constraints/preferences such as target states of charge.

  .. code-block:: json

     {
         "soc-targets": [
             {"datetime": "2024-02-05T08:00:00+01:00", "value": "8.2 kWh"},
             ...
             {"datetime": "2024-02-05T13:00:00+01:00", "value": "2.2 kWh"}
         ]
     }

- A variable quantity defined for specific time ranges, to describe dynamic constraints/preferences such as minimum state-of-charge requirements.

  .. code-block:: json

     {
         "soc-minima": [
             {"start": "2024-02-05T08:00:00+01:00", "duration": "PT2H", "value": "10.1 kWh"},
             ...
             {"start": "2024-02-05T13:00:00+01:00", "end": "2024-02-05T13:15:00+01:00", "value": "10.3 kWh"}
         ]
     }

  Note the two distinct ways of specifying a time period (``"end"`` in combination with ``"duration"`` also works).

  .. note:: In case a field defines partially overlapping time periods, FlexMeasures automatically resolves this.
            By default, time periods that are defined earlier in the list take precedence.
            Fields that deviate from this policy will note so explicitly.
            (For example, for fields dealing with capacities, the minimum is selected instead.)

- A reference to a sensor that records a variable quantity, which allows cross-referencing to dynamic contexts that are already recorded as sensor data in FlexMeasures. For instance, a site's contracted consumption capacity that changes over time.

  .. code-block:: json

     {
         "site-consumption-capacity": {"sensor": 55}
     }

  The unit of the data is specified on the sensor. A sensor reference can say more than which sensor to read: see :ref:`sensor_references` below.

A few fields don't hold a single variable quantity, but a *list* of them, whose values add up.
The ``soc-gain`` and ``soc-usage`` fields of the flex-model work this way, so that separate components (say, two loads draining the same buffer) can be described independently.
Each component takes any of the forms listed above, so a component defined for specific time ranges sits one level deeper than in those examples:

.. code-block:: json

   {
       "soc-usage": [
           "100 W",
           {"sensor": 23},
           [
               {"start": "2024-02-05T08:00:00+01:00", "duration": "PT2H", "value": "10.1 kW"},
               {"start": "2024-02-05T13:00:00+01:00", "duration": "PT2H", "value": "10.3 kW"}
           ]
       ]
   }


.. _sensor_references:

Sensor references
~~~~~~~~~~~~~~~~~

Besides naming the sensor, a reference can say *which* of its data to read, and what to do when there is none.

A source filter keeps the reference pointing at the right data even when multiple sources (e.g. a forecast and a schedule) record beliefs on the same sensor:

.. code-block:: json

   {
       "site-consumption-capacity": {"sensor": 55, "source-types": ["forecaster"]}
   }

The filter keys are ``source-types``, ``exclude-source-types``, ``source-account`` and ``sources``.
They work the same for every sensor reference, and are described in :ref:`data_source_filters`, which also sets the different spellings of these filters side by side.

A key a reference does not take is refused, naming the nearest key it does, so that a filter written in the singular here, or misspelled, fails rather than quietly dropping the filtering it was meant to apply.
Besides the filter keys, a reference takes ``sensor``, the ``default`` described next, and the cleaning bounds further below.

A reference can also name a ``default``: a fallback quantity to use for the moments where the sensor holds no value.

.. code-block:: json

   {
       "site-consumption-capacity": {"sensor": 55, "default": "15 kW"}
   }

Every time slot the sensor leaves empty is filled with this value, so a sparse sensor becomes densely constrained.
Take particular care with a fallback of ``0`` on a consumption or production capacity: if the sensor holds no value for the whole scheduling window, the resulting all-zero capacity is read as a physical statement about the device, and enforced strictly.

.. _cleaning_referenced_data:

Cleaning a referenced sensor's readings
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A sensor reference can clean the readings it points at before the scheduler uses them.
This helps when a sensor records the occasional implausible value, such as a negative reading from a meter that can only measure consumption:

.. code-block:: json

   {
       "inflexible-consumption": [{"sensor": 58, "lower": "0 kW", "snap": {"0 kW": ["0 kW", "0.1 kW"]}}]
   }

- ``lower`` / ``upper``: readings below or above these values are clipped to them.
- ``snap``: a mapping from a target value to an interval; readings inside the interval are replaced by the target.

The rules for snapping, clipping and units are the same for every data generator, and are described in :ref:`data_cleaning_on_input`.
Values missing from the sensor are left missing, so a ``default`` still fills them.

These are the same three fields a forecaster uses to clean the data it trains on, and to shape the forecasts it writes: see :ref:`cleaning_forecaster_inputs`.

.. _deleted_referenced_sensor:

When a referenced sensor is deleted
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Deleting a sensor keeps the rest of each flex-model and flex-context reference to it, and only unsets its sensor:

.. code-block:: json

   {
       "site-consumption-capacity": {"sensor": null, "default": "15 kW", "lower": "0 kW"}
   }

That way, the reference's default, cleaning bounds and source filters are still in place when you pick a new sensor for the field.
Until then, the scheduler uses the default as a fixed value.
Without a default, the scheduler ignores the field, so that a value one of the asset's ancestors sets for that flex-context field applies instead.
A reference with nothing besides its sensor is removed, and so is an entry in a list of references, such as ``inflexible-consumption``.

Only deleting a sensor leaves such a reference behind: one sent to the API is refused.
So a flex-context or flex-model holding one can only be saved again once a sensor is picked for it, or the reference is replaced by a fixed value.


.. _flex_context:

The flex-context
-----------------

The ``flex-context`` is independent of the type of flexible device that is optimized, or which scheduler is used.
With the flexibility context, we aim to describe the system in which the flexible assets operate, such as its physical and contractual limitations.
For multi-commodity scheduling problems, the flex-context can be defined separately per commodity (e.g. electricity and gas). See :ref:`tut_multi_commodity` for a hands-on example.
Each of these commodity contexts describes all that applies to the devices of its commodity, including how their constraints are relaxed, and at what breach prices.
Fields at the top level of a flex-context describe electricity, so when scheduling, they count as part of the electricity context, whose own fields take precedence.
They keep their meaning there: a top-level consumption price without a production price also serves as the electricity context's production price, as it does at the top level (unlike in a commodity context, see :ref:`commodity_context_defaults`).
The flex-context stored on an asset is combined with the one passed to the scheduler per commodity in the same way, with the passed fields taking precedence.

A *non-electricity* commodity that defines no energy prices and no capacity (grid-connection) fields in the flex-context (e.g. a heat or steam network without a grid connection) is treated as an internal node:
its devices must balance each other at every time step, so everything produced into the node is consumed from it within the same time step.
Electricity is the exception: it is always assumed to be grid-connected, so electricity without a price raises an error rather than becoming an internal node.
Devices that convert between commodities (such as a CHP unit, gas boiler or electric heater) are described in the flex-model, one entry per commodity port, tied together by a ``coupling`` group. See :ref:`tut_converters` for a worked example flex-model.

Fields can have fixed values, but some fields can also point to sensors, so they will always represent the dynamics of the asset's environment (as long as that sensor has current data).
The full list of flex-context fields follows below.
For more details on the possible formats for field values, see :ref:`variable_quantities`.

.. figure:: https://github.com/FlexMeasures/screenshots/raw/main/screenshot-asset-editflexcontext.png
   :align: center

   You can edit these settings also in the UI.

Where should you set these fields?
Within requests to the API or by editing the relevant asset in the UI.
If they are not sent in via the API (one of the endpoints triggering schedule computation), the scheduler will look them up on the flex-context field of the asset.
And if the asset belongs to a larger system (a hierarchy of assets), the scheduler will also search if parent assets have them set.



.. list-table::
   :header-rows: 1
   :widths: 20 25 90

   * - Field
     - Example value
     - Description
   * - ``commodity``
     - |COMMODITY_FLEX_CONTEXT.example|
     - .. include:: ../_autodoc/COMMODITY_FLEX_CONTEXT.rst
   * - ``inflexible-consumption``
     - |INFLEXIBLE_CONSUMPTION.example|
     - .. include:: ../_autodoc/INFLEXIBLE_CONSUMPTION.rst
   * - ``inflexible-production``
     - |INFLEXIBLE_PRODUCTION.example|
     - .. include:: ../_autodoc/INFLEXIBLE_PRODUCTION.rst
   * - ``inflexible-device-sensors``
     - |INFLEXIBLE_DEVICE_SENSORS.example|
     - .. include:: ../_autodoc/INFLEXIBLE_DEVICE_SENSORS.rst
   * - ``aggregate-consumption``
     - |AGGREGATE_CONSUMPTION.example|
     - .. include:: ../_autodoc/AGGREGATE_CONSUMPTION.rst
   * - ``aggregate-production``
     - |AGGREGATE_PRODUCTION.example|
     - .. include:: ../_autodoc/AGGREGATE_PRODUCTION.rst
   * - ``aggregate-power``
     - |AGGREGATE_POWER.example|
     - .. include:: ../_autodoc/AGGREGATE_POWER.rst
   * - ``consumption-price``
     - |CONSUMPTION_PRICE.example|
     - .. include:: ../_autodoc/CONSUMPTION_PRICE.rst
   * - ``production-price``
     - |PRODUCTION_PRICE.example|
     - .. include:: ../_autodoc/PRODUCTION_PRICE.rst
   * - ``site-power-capacity``
     - |SITE_POWER_CAPACITY.example|
     - .. include:: ../_autodoc/SITE_POWER_CAPACITY.rst
   * - ``site-consumption-capacity``
     - |SITE_CONSUMPTION_CAPACITY.example|
     - .. include:: ../_autodoc/SITE_CONSUMPTION_CAPACITY.rst
   * - ``site-production-capacity``
     - |SITE_PRODUCTION_CAPACITY.example|
     - .. include:: ../_autodoc/SITE_PRODUCTION_CAPACITY.rst
   * - ``site-peak-consumption``
     - |SITE_PEAK_CONSUMPTION.example|
     - .. include:: ../_autodoc/SITE_PEAK_CONSUMPTION.rst
   * - ``relax-constraints``
     - |RELAX_CONSTRAINTS.example|
     - .. include:: ../_autodoc/RELAX_CONSTRAINTS.rst
   * - ``site-consumption-breach-price``
     - |SITE_CONSUMPTION_BREACH_PRICE.example|
     - .. include:: ../_autodoc/SITE_CONSUMPTION_BREACH_PRICE.rst
   * - ``site-production-breach-price``
     - |SITE_PRODUCTION_BREACH_PRICE.example|
     - .. include:: ../_autodoc/SITE_PRODUCTION_BREACH_PRICE.rst
   * - ``site-peak-consumption-price``
     - |SITE_PEAK_CONSUMPTION_PRICE.example|
     - .. include:: ../_autodoc/SITE_PEAK_CONSUMPTION_PRICE.rst
   * - ``site-peak-production``
     - |SITE_PEAK_PRODUCTION.example|
     - .. include:: ../_autodoc/SITE_PEAK_PRODUCTION.rst
   * - ``site-peak-production-price``
     - |SITE_PEAK_PRODUCTION_PRICE.example|
     - .. include:: ../_autodoc/SITE_PEAK_PRODUCTION_PRICE.rst
   * - ``soc-minima-breach-price``
     - |SOC_MINIMA_BREACH_PRICE.example|
     - .. include:: ../_autodoc/SOC_MINIMA_BREACH_PRICE.rst
   * - ``soc-maxima-breach-price``
     - |SOC_MAXIMA_BREACH_PRICE.example|
     - .. include:: ../_autodoc/SOC_MAXIMA_BREACH_PRICE.rst
   * - ``priorities``
     - |PRIORITIES.example|
     - .. include:: ../_autodoc/PRIORITIES.rst
   * - ``soc-delta-breach-price``
     - |SOC_DELTA_BREACH_PRICE.example|
     - .. include:: ../_autodoc/SOC_DELTA_BREACH_PRICE.rst
   * - ``consumption-breach-price``
     - |CONSUMPTION_BREACH_PRICE.example|
     - .. include:: ../_autodoc/CONSUMPTION_BREACH_PRICE.rst
   * - ``production-breach-price``
     - |PRODUCTION_BREACH_PRICE.example|
     - .. include:: ../_autodoc/PRODUCTION_BREACH_PRICE.rst
   * - ``commitments``
     - |COMMITMENTS.example|
     - .. include:: ../_autodoc/COMMITMENTS.rst

.. [#old_consumption_price_field] This field replaced the ``consumption-price-sensor`` field, which only accepted an integer (sensor ID).

.. [#old_production_price_field] This field replaced the ``production-price-sensor`` field, which only accepted an integer (sensor ID).

.. [#asymmetric] ``site-consumption-capacity`` and ``site-production-capacity`` allow defining asymmetric contracted transport capacities for each direction (i.e. production and consumption).

.. [#minimum_capacity_overlap] In case this capacity field defines partially overlapping time periods, the minimum value is selected. See :ref:`variable_quantities`.

.. [#consumption] Example: with a connection capacity (``site-power-capacity``) of 1 MVA (apparent power) and a consumption capacity (``site-consumption-capacity``) of 800 kW (active power), the scheduler will make sure that the grid outflow doesn't exceed 800 kW.

.. [#penalty_field] Prices must share the same currency. Negative prices are not allowed (penalties only).

.. [#production] Example: with a connection capacity (``site-power-capacity``) of 1 MVA (apparent power) and a production capacity (``site-production-capacity``) of 400 kW (active power), the scheduler will make sure that the grid inflow doesn't exceed 400 kW.

.. [#breach_field] Breach prices are applied both to (the height of) the highest breach in the planning window and to (the area of) each breach that occurs.
                   That means both high breaches and long breaches are penalized.
                   For example, a :abbr:`SoC (state of charge)` breach price of 120 EUR/kWh is applied as a breach price of 120 EUR/kWh on the height of the highest breach, and as a breach price of 120 EUR/kWh/h on the area (kWh*h) of each breach.
                   For a 5-minute resolution sensor, this would amount to applying a SoC breach price of 10 EUR/kWh for breaches measured every 5 minutes (in addition to the 120 EUR/kWh applied to the highest breach only).

.. note:: If no (symmetric, consumption and production) site capacity is defined (also not as defaults), the scheduler will not enforce any bound on the site power.
          The flexible device can still have its own power limit defined in its flex-model.


.. _commodity_context_defaults:

Smart defaults for commodity-context grid connections
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

For multi-commodity scheduling problems, each entry of the top-level ``commodities`` list is itself a flex-context (a "commodity context") describing the grid connection for that commodity.
A commodity context that leaves out some or all of its grid-connection fields (``consumption-price``, ``production-price``, ``site-consumption-capacity``, ``site-production-capacity`` and ``site-power-capacity``) gets sensible defaults for the missing fields, rather than failing or silently leaving the grid unconstrained.

As a rule of thumb, a price given for a direction (consumption or production) implies a grid connection in that direction, with an unlimited capacity unless a capacity is also given; a capacity given for a direction (without a price) implies a zero ``consumption-price`` or ``production-price`` (respectively) in that direction; and anything not implied by a given field defaults to "no connection" (a zero capacity, as a soft constraint).
The exception is ``site-power-capacity`` given on its own, which sets a *hard* (symmetric) capacity limit instead.

This leads to the following defaults, depending on which fields are explicitly given:

- **Nothing given** (e.g. just ``{"commodity": "gas"}``): both ``site-consumption-capacity`` and ``site-production-capacity`` default to zero, as soft constraints (a breach is possible, but penalized). ``site-power-capacity`` stays unlimited.
- **Only** ``consumption-price``: Then, ``site-power-capacity`` and ``site-consumption-capacity`` stay unlimited; ``site-production-capacity`` defaults to zero (soft).
- **Only** ``production-price``: the mirror image, for production.
- **Only** ``site-consumption-capacity``: Then, ``site-power-capacity`` stays unlimited; ``consumption-price`` defaults to zero; ``site-production-capacity`` (and, transitively, ``production-price``) default to zero.
- **Only** ``site-production-capacity``: the mirror image, for production.
- **Only** ``site-power-capacity``: Then, a *hard* constraint applies at that capacity, with ``site-consumption-capacity`` and ``site-production-capacity`` both set equal to it, and ``consumption-price``/``production-price`` defaulting to zero.

When several fields are given, each rule only fills in the fields not already determined by a given field, per direction (consumption/production) independently.
Giving all capacity fields is perfectly valid, too: the directional capacities then act as soft constraints, within the hard ``site-power-capacity`` limit.
As a safety net, ``consumption-price`` still defaults to zero if it remains unset after applying the rules above, since the scheduler requires a resolvable consumption price.

.. note:: Setting ``relax-constraints`` to ``False`` on a commodity context that ends up with a smart-defaulted 0 hard capacity can make the schedule infeasible; FlexMeasures logs a warning in that case.

.. note:: These defaults also apply to an electricity context listed in ``commodities``, but not to the fields at the top level of a flex-context, where the production price falls back to the consumption price, and production is limited only by the site capacities given.
          So when rewriting a flex-context describing only electricity as a list of commodity contexts, also give the electricity context a ``production-price`` (e.g. the same as its ``consumption-price``), to keep allowing the site to produce.


.. _flex_models_and_schedulers:

The flex-models & corresponding schedulers
-------------------------------------------

FlexMeasures comes with a storage scheduler and a process scheduler, which work with flex models for storages and loads, respectively.

The storage scheduler is suitable for batteries and :abbr:`EV (electric vehicle)` chargers, and is automatically selected when scheduling an asset with one of the following asset types: ``"battery"``, ``"one-way_evse"`` and ``"two-way_evse"``.

The process scheduler is suitable for shiftable, breakable and inflexible loads, and is automatically selected for asset types ``"process"`` and ``"load"``.


We describe the respective flex models below.

These fields can be configured in the UI editor on the asset properties page or sent through the API (one of the endpoints to trigger schedule computation, or using the FlexMeasures client) or through the CLI (the command to add schedules).

.. figure:: https://github.com/FlexMeasures/screenshots/raw/main/screenshot_asset_flexmodel.png
   :align: center

   You can edit these settings also in the UI.


Storage
~~~~~~~~

For *storage* devices, the FlexMeasures scheduler deals with the state of charge (SoC) for an optimal outcome.
You can do a lot with this ― examples for storage devices are:

- batteries
- :abbr:`EV (electric vehicle)` batteries connected to charge points
- hot water storage ("heat batteries", where the SoC relates to the water temperature)
- pumped hydro storage (SoC is the water level)
- water basins (here, SoC is supposed to be low, as water is being pumped out)
- buffers of energy-intensive chemicals that are needed in other industry processes


The ``flex-model`` for storage devices describes to the scheduler what the flexible asset's state is,
and what constraints or preferences should be taken into account.

The full list of flex-model fields for the storage scheduler follows below.
For more details on the possible formats for field values, see :ref:`variable_quantities`.

.. list-table::
   :header-rows: 1
   :widths: 20 40 80

   * - Field
     - Example value
     - Description
   * - ``commodity``
     - |COMMODITY_FLEX_MODEL.example|
     - .. include:: ../_autodoc/COMMODITY_FLEX_MODEL.rst
   * - ``coupling``
     - |COUPLING.example|
     - .. include:: ../_autodoc/COUPLING.rst
   * - ``coupling-coefficient``
     - |COUPLING_COEFFICIENT.example|
     - .. include:: ../_autodoc/COUPLING_COEFFICIENT.rst
   * - ``priority``
     - |PRIORITY.example|
     - .. include:: ../_autodoc/PRIORITY.rst
   * - ``consumption``
     - |CONSUMPTION.example|
     - .. include:: ../_autodoc/CONSUMPTION.rst
   * - ``production``
     - |PRODUCTION.example|
     - .. include:: ../_autodoc/PRODUCTION.rst
   * - ``state-of-charge``
     - |STATE_OF_CHARGE.example|
     - .. include:: ../_autodoc/STATE_OF_CHARGE.rst
   * - ``soc-at-start``
     - |SOC_AT_START.example|
     - .. include:: ../_autodoc/SOC_AT_START.rst
   * - ``soc-unit``
     - |SOC_UNIT.example|
     - .. include:: ../_autodoc/SOC_UNIT.rst
   * - ``soc-min``
     - |SOC_MIN.example|
     - .. include:: ../_autodoc/SOC_MIN.rst
   * - ``soc-max``
     - |SOC_MAX.example|
     - .. include:: ../_autodoc/SOC_MAX.rst
   * - ``soc-minima``
     - |SOC_MINIMA.example|
     - .. include:: ../_autodoc/SOC_MINIMA.rst
   * - ``soc-maxima``
     - |SOC_MAXIMA.example|
     - .. include:: ../_autodoc/SOC_MAXIMA.rst
   * - ``soc-targets``
     - |SOC_TARGETS.example|
     - .. include:: ../_autodoc/SOC_TARGETS.rst
   * - ``soc-gain``
     - |SOC_GAIN.example|
     - .. include:: ../_autodoc/SOC_GAIN.rst
   * - ``soc-usage``
     - |SOC_USAGE.example|
     - .. include:: ../_autodoc/SOC_USAGE.rst
   * - ``roundtrip-efficiency``
     - |ROUNDTRIP_EFFICIENCY.example|
     - .. include:: ../_autodoc/ROUNDTRIP_EFFICIENCY.rst
   * - ``charging-efficiency``
     - |CHARGING_EFFICIENCY.example|
     - .. include:: ../_autodoc/CHARGING_EFFICIENCY.rst
   * - ``discharging-efficiency``
     - |DISCHARGING_EFFICIENCY.example|
     - .. include:: ../_autodoc/DISCHARGING_EFFICIENCY.rst
   * - ``storage-efficiency``
     - |STORAGE_EFFICIENCY.example|
     - .. include:: ../_autodoc/STORAGE_EFFICIENCY.rst
   * - ``prefer-charging-sooner``
     - |PREFER_CHARGING_SOONER.example|
     - .. include:: ../_autodoc/PREFER_CHARGING_SOONER.rst
   * - ``prefer-curtailing-later``
     - |PREFER_CURTAILING_LATER.example|
     - .. include:: ../_autodoc/PREFER_CURTAILING_LATER.rst
   * - ``power-capacity``
     - |POWER_CAPACITY.example|
     - .. include:: ../_autodoc/POWER_CAPACITY.rst
   * - ``consumption-capacity``
     - |CONSUMPTION_CAPACITY.example|
     - .. include:: ../_autodoc/CONSUMPTION_CAPACITY.rst
   * - ``production-capacity``
     - |PRODUCTION_CAPACITY.example| (only consumption)
     - .. include:: ../_autodoc/PRODUCTION_CAPACITY.rst
   * - ``operation-modes``
     - |OPERATION_MODES.example|
     - .. include:: ../_autodoc/OPERATION_MODES.rst
   * - ``react``
     - |REACT.example|
     - .. include:: ../_autodoc/REACT.rst
   * - ``group``
     - |GROUP.example|
     - .. include:: ../_autodoc/GROUP.rst
   * - ``inflexible-consumption``
     - ``{"sensor": 3}``
     - .. include:: ../_autodoc/INFLEXIBLE_CONSUMPTION.rst
   * - ``inflexible-production``
     - ``{"sensor": 3}``
     - .. include:: ../_autodoc/INFLEXIBLE_PRODUCTION.rst

.. [#quantity_field] Can only be set as a fixed quantity.

.. [#soft_by_default] SoC minima and maxima are relaxed into soft constraints by default, receiving default breach prices, so the scheduler gets as close as possible to them when they cannot all be met. Setting ``relax-soc-constraints`` (or the umbrella ``relax-constraints``) to false keeps them hard, unless breach prices are supplied explicitly.

.. [#maximum_overlap] In case this field defines partially overlapping time periods, the maximum value is selected. See :ref:`variable_quantities`.

.. [#minimum_overlap] In case this field defines partially overlapping time periods, the minimum value is selected. See :ref:`variable_quantities`.

.. [#projecting_scheduling_constraints] Off-tick ``soc-targets``, ``soc-minima`` and ``soc-maxima`` are projected to the surrounding scheduling ticks. See :ref:`projecting_scheduling_constraints`.

.. [#zero_capacity] A value of zero is read as a statement about the device rather than an economic limit, but only when it holds for the whole scheduling window. A capacity that is zero throughout says the device cannot flow in that direction at all (a heat pump cannot produce), and is enforced strictly, even where device capacity relaxation is in effect. A zero covering only part of the window says "not right now" (keeping an EV charger idle during a calendar car reservation, say), and remains breachable at the applicable breach price like any other limit.

For more details on the possible formats for field values, see :ref:`variable_quantities`.


.. _reaction_rules:

Reacting to deviations at the connection
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

.. warning::

    Reacting to deviations is experimental. The design of the reaction rules is not final yet:
    please test them, but expect breaking changes, which may come without a deprecation period.
    The ``react`` field of the flex-model and the ``reaction`` field of the schedule response are not part of the stable API v3,
    so do not rely on them in production yet.

A schedule plans each device's power against a forecast of the uncontrolled power at the connection (the base load and generation behind the main meter).
For a device whose flex-model sets ``react`` to true, the scheduler also tells the client how the device should react locally when the meter deviates from that forecast,
so the site keeps to the plan's intent between two schedule triggers.

Reaction rules carry the economic intent of the plan; they are not a protection function.
They rest on forecasts, on a schedule that may be out of date, on the devices that opted in and their bands,
and on the controller's own measurements, timing and communication.
Keeping a connection, fuse or other physical limit within its rating remains the job of the installation's own protection,
which should work independently of FlexMeasures and of these rules.
A local load balancer, such as a charger's dynamic load balancing, holds a limit of its own by curtailing loads,
usually set with a margin below the physical rating or at a contracted capacity: in effect a soft limit, enforced locally.
Keep it in place; where its limit is also a site capacity in the flex-context, the plan avoids it, and the rules and the load balancer lean against the same limit.
What the load balancer curtails shows to the rules as a deviation from the plan (or from the forecast, for a load FlexMeasures does not schedule),
which lowers what the reacting devices are asked to absorb; so whichever of the two reacts first takes the rise.
A site capacity in the flex-context is a limit the plan respects and the rules lean against, not one FlexMeasures enforces.

Where it pays to react hinges on the price kink.
The price kink is the bend in the cost of the connection as a function of its net power:
at 0 kW where importing costs the consumption price and exporting earns only the lower production price, or at a capacity that binds.
A site capacity binds where the plan sits at it, whether it is a hard limit or a breach-priced one (as ``site-consumption-capacity`` and ``site-production-capacity`` are by default),
since crossing a breach-priced limit costs the breach price.
Where the plan breaches such a limit on purpose, it is off that kink: beyond the limit, each kW costs the breach price on top of the energy price, which the plan found worth paying, so the breached limit is no kink beyond it, and the headroom (below) reaches past it in that direction; on the way back, the cost bends at the limit again, so it bounds the headroom on that side.
Only the window's largest breach is priced once more (the peak part of the breach price), so where two or more slots tie at that peak, a rise in one of them raises the peak, while a drop leaves it to the others: the planned connection power is a kink in each of them.
Where the plan traded that peak (a device could have gone further beyond the limit, and one back towards it, but the plan kept them there), the device holds the planned connection power in those slots, so a deviation does not raise the peak.
A slot alone at the peak is no kink: a drop there lowers the peak as much as a rise raises it.
The plan sits on such a kink, so a deviation there is best absorbed by the device.

Each schedule value of such a device then comes with an entry of the ``reaction`` array, served by ``GET /api/v3_0/sensors/<id>/schedules/<uuid>``.
Its values share one sign convention with the schedule values: the one the response states as ``sign-convention`` (``consumption-positive`` by default, or ``production-positive``).
That goes for the ``reference``, both axes of the ``curve``, and each group's ``reference`` and ``range``.
A deviation is the uncontrolled power minus the reference in that convention: consumption-positive, a positive deviation is more uncontrolled consumption (or less production).
So a device absorbing a deviation one to one has a slope of -1 in either convention.
The examples below are consumption-positive.
Each entry holds:

- ``reference``: the uncontrolled power the plan is balanced against, in the schedule's unit, uncontrolled as the client sees it: everything at the connection but the devices that set ``react``. Usually this is the power the plan assumed for it: the uncontrolled forecast, plus the plans of the flexible devices that did not set ``react``, so that a device deviating from its plan counts as a deviation. Where a device's operation modes make the plan miss the price kink (the power that would balance the connection falls in a gap between two of its ranges, and the plan sits at the gap's edge), it is the balance point instead: the forecast shifted by the plan's miss, which is the negative of the planned device power where the plan holds the connection at zero, and the capacity minus the planned device power where a capacity binds;
- ``curve``: the device's setpoint for each deviation from the reference, as a list of ``[deviation, setpoint]`` pairs in the schedule's unit and sign convention, with ascending deviations (see :ref:`reaction_curve`). Where the device does not react in a slot, the curve is a single point at the scheduled value, so it gives the plan whatever the deviation.

The client evaluates the reaction itself.
Writing ``p`` for the scheduled value, ``meter`` for the measured net power at the connection and ``m_uncontrolled`` for ``meter - Σ device power``,
with ``Σ device power`` the power of the devices that set ``react``: the measured power of each one whose curve is not flat in the slot, and the planned power of the others,
so that a device deviating from its plan while it does not react in that slot counts as a deviation (flexible devices that did not set ``react`` are part of the reference, so the same holds for them),
the deviation is ``m_uncontrolled - reference``, and the device's setpoint for the slot is the curve's value at that deviation.
Where the reference is the forecast, the deviation is zero when the connection behaves as forecast, and the curve gives the plan.
Devices react in series, in the order of the flex-model, each absorbing what the devices before it could not:
the deviation handed to the next device is the deviation minus what the devices before it moved.
So a client needs to know every device that set ``react``, and their order: the flex-model it sent with the trigger says so.
Where ``react`` is set in a flex-model stored on the asset instead, the client finds those devices among the sensors the finished job lists in its result's ``outputs`` (``GET /api/v3_0/jobs/<uuid>``):
they are the ones whose schedule comes with a ``reaction`` array; their order is that of the stored flex-model.
The order is that of the flex-model the scheduler ends up with, merging the trigger's flex-model with the ones stored on assets:
with every flex-model stored on assets, it follows the asset tree (the site first, then each child asset by asset ID, followed by its own children);
where the trigger passes flex-models too, the devices with a flex-model only on their asset come first, and the trigger's devices follow in the trigger's order
(see ``collect_flex_config`` in ``flexmeasures/data/models/planning/__init__.py``).
To set the order, list every device in the trigger: an entry with just its ``asset`` is enough, as the rest of its flex-model then comes from the asset.
With the default joint chain, the total the devices move should not depend on the order, but which device takes a deviation does:
of two equal batteries, swapping their order swaps which of them takes it.
A client that cannot measure one of them, or knows no plan for it, cannot compute the deviation, and should follow the plan.

.. _reaction_curve:

The reaction curve
""""""""""""""""""

The curve is linear between two points and flat beyond its first and last point.
A repeated deviation is a jump between two of the device's operation modes; right at a jump, the setpoint on the side of zero deviation applies, so the device moves only once it must.
A jump at exactly zero deviation has no such side: there, the device keeps its scheduled value (one of the jump's two setpoints).
No segment between two different deviations runs through a hole between the device's modes.
Where the curve jumps between two operation modes, a device (a charger with a minimum power, say) can switch on and off as the deviation changes a little; near a group limit this shows too.
The curve does not damp this.
A client that holds a switch no longer follows the curve, and the limits the curve keeps are then not guaranteed: follow at once any switch away from the planned mode.
Clients must evaluate any curve this way, whatever its number of points, rather than assume a shape: later versions of FlexMeasures may serve curves with more points for the same device.

Where the curve slopes, the device absorbs the deviation; where it is flat, the device lets the deviation pass to the connection, as absorbing it would cost more than letting it through.
For example, a battery planned at 0 kW gets the curve below (consumption-positive): it absorbs a deviation one to one beyond the kinks around its plan, up to its power capacity,
and lets the deviation pass between them.
Served production-positive, the same curve is ``[[-14.5, 5], [-9.5, 0], [2.5, 0], [7.5, -5]]``: both axes negated, and the points in reverse order, so the deviations ascend again.

.. figure:: https://raw.githubusercontent.com/FlexMeasures/screenshots/main/reaction-curves/reaction-curve-battery.png
    :width: 600px

    A battery's curve ``[[-7.5, 5], [-2.5, 0], [9.5, 0], [14.5, -5]]``: absorb, let pass, absorb.

For each deviation, the setpoint is the power, among the device's ranges, that minimises the cost of every commitment the device moves, with every kink at once,
without taking the connection past a hard site capacity: that is a constraint, not a price, so no value the device puts on its energy outweighs it (where no power keeps the connection within it, the one that crosses it least wins).
At the connection, the commitments are the price kink (the consumption price less the production price), breach-priced site capacities (their breach price),
and custom commitments in the flex-context's ``commitments`` (their up price less their down price, at their baseline), such as a stepped tariff.
Custom commitments scoped to some devices count too, taking the other devices they cover to keep their plans.
The capacities of a group of devices the device belongs to (see :ref:`intermediate_power_constraints`) are not in the curve:
each group comes with the device's reaction object, under ``groups``, with its own reference and range, and the client keeps the group within them.

.. code-block:: json

    {
        "reference": 1.5,
        "curve": [[-6.0, 9.5], [4.0, -0.5]],
        "groups": [
            {"group": {"asset": 12}, "members": [{"sensor": 3}, {"sensor": 4}], "reference": 4.5, "range": [-10.5, 1.5]}
        ]
    }

The group is referenced as in the flex-model's ``group`` field, and its members by their power sensors, as sensor references.
The group's reference is its planned flow (here a charger planned at 4.5 kW and a battery at 0 kW behind a feeder with a ``power-capacity`` of 6 kW),
and its range the lowest and highest deviation of the group's flow from it that its limits allow (``null`` on a side without a limit):
its hard ``power-capacity``, and its breach-priced ``consumption-capacity`` and ``production-capacity`` where the plan keeps within them.
The client caps the device's setpoint so that the group's flow stays within ``reference + range``,
given what the group's other members (``members``, by power sensor) run at that moment: the setpoints of those before it in the order of the flex-model, and the power of the others.
A member the client does not control counts at its measured power, or at its plan where the client does not measure it.
An inflexible device joins a group through its own flex-model entry (see :ref:`inflexible_devices_in_flex_model`); it is then among the members, and its forecast counts in the group's reference.
What the cap leaves of the deviation passes to the devices after it, like anything a device does not absorb;
so with a charger and a battery behind a feeder, and a PV panel outside it, extra sun the feeder cannot take is curtailed.
A device held from moving (by its own mode policy, say) leaves the group's room to the devices after it.

The curves and the range deal with different surprises.

- A deviation of the uncontrolled power (base load, sun): each member's own curve answers it.
- Where breaching a group's breach-priced limit pays for such a deviation: the group's curve says how far.
- A surprise of a flexible device (a car plugged in early, a battery found full, curtailable PV that is not curtailed): no curve covers it; the group's range is the fence it has to stay within.
- A hard limit gets no curve: it is never to be crossed.

A device's curve is a function of the deviation of the uncontrolled power (the base load and generation that FlexMeasures does not schedule), wherever on the site it occurs,
and says how the device answers that deviation.
The flexible devices can surprise too: a car plugged in early, a battery that turns out to be full, or a curtailable PV panel that is not curtailed and produces more than its plan, whose extra power the client steers into a charger.
Such a surprise is not on the curves' axis, so no curve accounts for it.
The range is what bounds it: it tells the client how far the group's flow may go, for whatever reason, without breaching a limit.
For example, take a feeder with a 6 kW limit, a battery behind it planned to charge 1.5 kW, and a charger behind it planned to idle, while the uncontrolled power is as forecast.
When a car arrives early and needs 3 kW, the range lets the charger take it while the battery keeps charging: a feeder flow of 4.5 kW.
Without the range, the client would only know the group's planned flow of 1.5 kW, and would have to make the car wait, or discharge the battery to make room, for a limit never at risk.
Where a breach-priced limit narrows the range, the group also gets a ``curve`` of how far the group's flow pays to deviate per deviation of the uncontrolled power,
as ``[deviation, group deviation]`` pairs (read like a device's curve).
A group with only a hard limit gets no curve: its range is all the client needs.
The client keeps the group within its range, widened as far as the curve goes at the deviation it sees:
the group gives way where breaching its limit costs less than what the connection would cost otherwise (an export the site cannot take, say), and holds elsewhere.
The curve never goes past the group's hard ``power-capacity``, so it holds all a client needs of it.
The curve counts each device's value of energy and the breach price, and walks the chain as the client does; it is exact, with a point wherever the chain has a kink, and a repeated deviation where it jumps.
Each member moves freely within the room the members before it leave, and past it where breaching pays to it, so the curve reaches what all members can take together, whatever their order.
For example, take a charger (idle, or charging between 1.4 and 7.4 kW) and a 10 kW battery, both empty, behind a feeder with a physical ``power-capacity`` of 100 kW and a breach-priced ``consumption-capacity`` of 6 kW,
at a site with a hard export limit of 10 kW and 2 kW of surplus sun, which the plan stores in the battery while the charger idles (the charger comes first in the flex-model).
The feeder then gets

.. code-block:: json

    {
        "group": {"asset": 12},
        "members": [{"sensor": 3}, {"sensor": 4}],
        "reference": 2.0,
        "range": [-102.0, 4.0],
        "curve": [[-60.8, 15.4], [-25.4, 15.4], [-14.0, 4.0], [-4.0, 4.0], [2.0, -2.0], [60.8, -2.0]]
    }

The range's low side is the 100 kW physical capacity, as the feeder has no breach-priced production capacity, and its high side the 6 kW breach-priced one, 4 kW above the plan.
The battery takes the first 4 kW of extra sun within that room, as storing it is worth more than exporting it.
The feeder then holds at 6 kW until the deviation passes −14 kW, beyond which the export limit would be breached otherwise,
and then gives way kW for kW, up to what its members can take together: 15.4 kW over its plan (the battery's remaining 8 kW and the charger's 7.4 kW), from −25.4 kW on.
Towards positive deviations, the curve only follows the battery charging less, within the range, so it changes nothing there.
The group curve widens the range only for a deviation of the uncontrolled power, as only that lies on its axis:
a surprise of a flexible device has to fit within the range as served, so for that, the client holds the group at a breach-priced limit, even where breaching it would pay.
Mostly, that only costs money (a car that arrives early waits, where breaching would pay).
But a curtailable PV panel that is not curtailed, inside or outside the group, is such a surprise too:
the client holds the group at its breach-priced limit rather than let its batteries take the extra sun, so the site can go past its hard export limit, by up to the surprise.
A client that counts a deviation it cannot control (a curtailable PV panel that is not curtailed, a battery found full) as uncontrolled power when it reads the curves would avoid this;
FlexMeasures may serve something for that later.
The group's ``range`` and ``curve`` come with the reaction object of each of its members, rather than with a schedule of the group itself:
a group referenced by its ``asset`` has no power sensor, so no schedule of its own, and the client caps each member by the group as it walks the chain,
so it finds what it needs with the device it is setting, in the one response it already reads for it.
Against the cost of these commitments stands what the energy is worth to the device itself, its marginal value:
a device without a stock, such as a PV panel, values its power at nothing, as the plan does;
a device with a stock values a kWh more (or less) by the best trade the plan leaves it with another slot, such as charging less later, or discharging more later,
and only where its stock stays within its limits in between (a soft limit counts at its breach price).
Where the plan holds a device strictly within its own bounds, that value equals the plan's marginal price, so a deviation between the kinks around the plan passes.
Where the plan holds it at one of its own bounds, the value may differ: a battery discharging all it can into a dear hour, before a cheap one, keeps discharging when the load drops, rather than holding the import at a capacity.
And at a kink the plan sits on, the value decides the side: a curtailed PV panel at an export limit produces more when the load rises, but is not curtailed further to fill an import capacity at a positive price.
Where several powers cost the same, the one nearest the plan wins.
So at a hard capacity a device jumps to its next mode exactly where its current mode stops keeping the connection within it,
at a breach-priced one where the breach costs as much as over-absorbing past another kink, and on the price kink halfway across the hole.

.. figure:: https://raw.githubusercontent.com/FlexMeasures/screenshots/main/reaction-curves/reaction-curve-charger-kink.png
    :width: 600px

    A charger that is off, or charges between 1.4 and 7.4 kW, on the price kink: staying off and charging 1.4 kW cost the same halfway across the hole,
    so its curve ``[[-7.4, 7.4], [-1.4, 1.4], [-0.7, 1.4], [-0.7, 0]]`` jumps at a deviation of -0.7 kW.

Right after a jump, the device absorbs more than needed, by a margin that shrinks to nothing as the deviation grows towards the next mode.
The peak breach of a breach-priced site capacity (the "any breach" part of its breach price, charged once for the largest breach in the window) counts too, as one more kink:
seen from one slot, with the other slots keeping their plans, it costs its price beyond the largest breach the plan has in the other slots, or beyond the capacity where they breach nothing.
So a device absorbs a deviation that would raise the peak more readily than one that stays within a breach the window has anyway.
Breaches before the schedule's start, such as an earlier peak in the same billing month, are not known to the curve.
Not yet counted in the curve, in a device's value: storage losses, the device's own commitments, and trades through other devices.

The curve says which mode the cost prefers at each deviation; whether and when the device actually changes mode is up to the client's own policy for the device,
such as a minimum time between two mode changes, or a minimum time in a mode, against flapping around a jump.
The curve itself holds no state.

The flat stretch of the curve that contains zero deviation is what an earlier design called the headroom: the deviations the device lets pass, as they cross no kink.
Other flat stretches are not: a device holding a mode at its edge, for example, lets a deviation pass for a while before it jumps, which is not the same as having nothing to gain from absorbing it.
To tell whether the device absorbs a deviation, a client looks at the slope of the curve at that deviation.
A deviation beyond the curve's first or last point leaves the device at that point's setpoint, and the rest of the deviation to the devices after it, or to nobody:
that is the band exit, where a controller triggers a new schedule.

For example, an idle charger that can charge between 1.4 and 7.4 kW or between 9 and 11 kW, on a site exporting 7.5 kW with a hard export limit of 10 kW, gets

.. code-block:: json

    {"reference": -7.5,
     "curve": [[-13.5, 11], [-11.5, 9], [-9.9, 9], [-9.9, 7.4], [-3.9, 1.4], [-2.5, 1.4], [-2.5, 0]]}

It stays idle until 2.5 kW of extra sun brings the export to the limit, jumps to 1.4 kW there, follows the sun from 3.9 kW of it up to 7.4 kW,
jumps to 9 kW where 7.4 kW no longer keeps the export within the limit, and follows the sun again from 11.5 kW of it.

.. figure:: https://raw.githubusercontent.com/FlexMeasures/screenshots/main/reaction-curves/reaction-curve-charger-holes.png
    :width: 100%

    The charger's setpoint (left) never runs through one of its holes (shaded), and the connection (right) never crosses the export limit:
    each jump comes exactly where the current mode stops keeping the export within it.

For another example, take a slot in which the site imports 11.363 kW: 1.5 kW of base load, an EV that does not react charging at 11 kW,
and a battery discharging 1.137 kW of the 5 kW it could, so the reference is 12.5 kW.
Import costs 100 EUR/MWh in this hour and 101 EUR/MWh in the next, feed-in pays 10 EUR/MWh,
and a breach-priced import limit (``site-consumption-capacity``) stands at 12 kW.
The connection's cost bends at 0 kW, the price kink, and at 12 kW, the limit; in between, every kWh costs the import price.
So the battery gets

.. code-block:: json

    {"reference": 12.5,
     "curve": [[-17.5, 5], [-11.363, -1.137], [0.637, -1.137], [4.5, -5]]}

The client measures how far the base load deviates from its forecast:

- A rise of 2 kW lies 1.363 kW beyond the flat stretch, which ends where the site reaches the limit.
  The battery discharges ``-1.137 - 1.363 = -2.5`` kW,
  and the site imports ``11.363 + 2 - 1.363 = 12`` kW: at the limit, and no further.
- A rise of 0.5 kW lies within the flat stretch, so the battery keeps to its plan, and the site imports 11.863 kW.
  Absorbing it would only move the battery's energy from the dearer next hour into this one.
- A drop of 2 kW lies within the flat stretch too, far from the price kink, so the battery keeps to its plan, and the site imports 9.363 kW.

The curves are computed at the scheduling resolution.
A sensor with a coarser resolution keeps a slot's curve only where the curves of all its sub-slots agree (the same reference and the same curve), and the curve gives the served value at zero deviation;
any other slot gets the mean of the sub-slot references, and a single point at the served value as its curve.

Absorbing a deviation costs the device energy (or adds energy) that nothing in the rules makes up for, so its state of charge drifts from the plan;
so a controller that follows the rules must trigger a new schedule after absorbing:
once the state of charge has drifted by a set amount from the plan, and in any case before a target.
Likewise, when a deviation goes beyond the curve's ends (the band exit), trigger a new schedule.

The rules live in the scheduling job's meta data, and so expire with the job.
Reading the rules of a schedule from sensor data, after the job has expired, is not supported yet.


.. _intermediate_power_constraints:

Intermediate power constraints
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

In a multi-device flex-model list, a device entry may declare a ``group`` field referencing a group of devices, for example a hybrid inverter shared by a battery and PV installation, or a feeder shared by several devices. This lets you model an intermediate power constraint that sits between the individual devices and the site as a whole.

The recommended way to identify a group is by the **asset** that represents the shared equipment — a node in your asset tree, such as the inverter. This is the form that composes with flex-models stored on the asset tree and with multi-level hierarchies (see below), and it is what stored configurations naturally produce:

- ``{"asset": <asset id>}``: the group is identified by the flex-model entry on that asset (typically a sub-EMS/asset in the asset tree, such as the inverter in the example below). Such a group entry defines no power sensor of its own; instead, like any other asset-only entry, it may define ``consumption`` and/or ``production`` output sensor references (see below) on which the group's aggregate power gets saved.

Alternatively, a group can be identified by a **power sensor**. This is handy for compact, one-shot flex-models passed via the API, or when you already have an aggregate power sensor (e.g. a metered inverter feed) on which to record the group's schedule:

- ``{"sensor": <power sensor id>}``: the group is identified by a power sensor, which itself gets its own flex-model entry (typically passed alongside the device entries).

Either way, the group reference's target (asset or sensor) gets its own flex-model entry, defining constraints on the group's aggregate (summed) power:

- ``power-capacity`` on the group is a **hard** constraint (applied in both directions).
- ``consumption-capacity`` and ``production-capacity`` on the group are **soft** constraints, enforced with the same default breach prices used at the site level (10000 currency/kW); users cannot configure custom breach prices for groups.

The group's scheduled aggregate power is saved as a schedule output, following the same conventions used for any device's schedule output:

- For an asset-referenced group (an asset-only entry), the aggregate power is saved via its ``consumption`` and/or ``production`` output sensor references: with only ``consumption`` set, the full profile is saved consumption-positive; with only ``production`` set, the full profile is saved production-positive (i.e. sign-flipped before saving); with both set, the profile is split into its non-negative part (saved to ``consumption``) and its non-positive part (saved, as a positive magnitude, to ``production``).
- For a sensor-referenced group (whose flex-model entry has a ``sensor`` field), the aggregate power is saved directly to that sensor.

Groups can be nested (a group entry may itself reference a parent group), but cyclic references are rejected. Groups require a multi-device flex-model; they are rejected when scheduling a single sensor.

The recommended, tree-based way to configure a group is to define the whole flex-model on the asset tree in the DB, with no flex-model needed in the scheduling trigger at all: each device asset carries its own (partial) flex-model, including a ``group`` field pointing at the parent asset that represents the shared equipment, and that parent asset's own flex-model defines the group's constraints and output sensor(s). Triggering a schedule for the top-level site asset with an empty (or omitted) ``flex-model`` then collects the full configuration from the tree. For a hands-on walkthrough (including how to store flex-models on assets, and where the resulting schedules end up), see :ref:`tut_toy_schedule_group_constraints`.

The sensor-referenced form is convenient when you pass the whole flex-model in one go via the API. For example, a 2.5 kW hybrid inverter (sensor 5) shared by a battery (sensor 1) and PV installation (sensor 2), taken from `issue #2092 <https://github.com/FlexMeasures/flexmeasures/issues/2092>`_:

.. code-block:: json

    [
        {"sensor": 1, "power-capacity": "2 kW", "group": {"sensor": 5}},
        {"sensor": 2, "production-capacity": "2 kW", "consumption-capacity": "0 kW", "group": {"sensor": 5}},
        {"sensor": 5, "power-capacity": "2.5 kW"}
    ]

Here, the battery and PV installation may each individually schedule up to 2 kW, but their combined power flowing through the shared inverter is hard-limited to 2.5 kW.

.. _inflexible_devices_in_flex_model:

Inflexible devices in the flex-model
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Inflexible (measured) devices can be modelled in the flex-model too — for example, an unschedulable base load. To do so, model the inflexible device as its own asset and give its flex-model entry a single ``inflexible-consumption`` or ``inflexible-production`` reference to the sensor recording its power (the field name sets the sign convention, and source filters may be added). Such an entry carries no schedulable-device fields; it simply declares a fixed device whose power is accounted for. Like any device entry, it may set a ``commodity`` (defaulting to electricity), and its fixed power is then netted into that commodity's grid connection.

There are two places to declare an inflexible device, and the choice is about *where* it belongs rather than *what* it does. Listing its sensor in the flex-context's ``inflexible-consumption``/``inflexible-production`` fields describes plain site base load, which is a property of the connection. Giving it its own flex-model entry describes a device that sits somewhere specific in the asset tree — under a particular inverter, feeder or commodity — which is a property of the device. Both net the same fixed power into the grid connection.

The ``group`` field is optional on such an entry. Without it, the device is simply accounted for under the grid connection (just like listing its sensor in the flex-context's ``inflexible-consumption``/``inflexible-production`` fields, only declared on the asset instead). With it, the device *also* joins that group through the ordinary ``group`` field, exactly like a flexible member (the group's own flex-model entry, defining its capacities, must still be present), so that its fixed load or supply additionally counts towards the group's intermediate power constraint — for example, a base load sitting behind the same inverter or feeder as a battery.


Usually, not the whole flexibility model is needed.
FlexMeasures can infer missing values in the flex model, and even get them (as default) from the sensor's attributes.

You can add new storage schedules with the CLI command ``flexmeasures add schedule``.

If you model devices that *buffer* energy (e.g. thermal energy storage systems connected to heat pumps), we can use the same flexibility parameters described above for storage devices.
However, here are some tips to model a buffer correctly:

   - Describe the thermal energy content in kWh or MWh.
   - Set ``soc-minima`` to the accumulative usage forecast.
   - Set ``charging-efficiency`` to the sensor describing the :abbr:`COP (coefficient of performance)` values.
   - Set ``storage-efficiency`` to a value below 100% to model (heat) loss.

   For a hands-on example of a heat buffer fed by multiple devices, see :ref:`tut_multi_feed_storage`.

If the flex model describes an infeasible problem for the storage scheduler, the failure should remain visible.
By default, ``soc-minima`` and ``soc-maxima`` are relaxed into soft constraints, so the scheduler can still return a useful schedule when these boundaries cannot be fully met.
Setting either ``relax-soc-constraints`` or ``relax-constraints`` to ``false`` in the flex-context keeps them as hard constraints.
Exact ``soc-targets``, physical ``soc-min`` / ``soc-max`` bounds, and ``power-capacity`` (in the flex-model) and ``site-power-capacity`` (in the flex-context) remain hard constraints.
If those hard constraints make the problem infeasible, the scheduling job fails instead of producing a fallback schedule.

It is important to take note of these failures. Often, misconfigured flex models are the reason.

For a hands-on tutorial on using some of the storage flex-model fields, head over to :ref:`tut_v2g` use case and `the API documentation for triggering schedules <../api/v3_0.html#post--api-v3_0-assets-id-schedules-trigger>`_.
For further hands-on examples, see :ref:`tut_multi_feed_storage` (multiple devices feeding one shared storage) and :ref:`tut_multi_commodity` (devices on different commodities scheduled together).

Finally, are you interested in the linear programming details behind the storage scheduler?
Then head over to :ref:`storage_device_scheduler`!
You can also review the current flex-model for storage in the code, at ``flexmeasures.data.schemas.scheduling.storage.StorageFlexModelSchema``.


Shiftable loads (processes)
~~~~~~~~~~~~~~~~~~~~~~~~~~~

For *processes* that can be shifted or interrupted, but have to happen at a constant rate (of consumption), FlexMeasures provides the ``ProcessScheduler``.
Some examples from practice (usually industry) could be:

- A centrifuge's daily work of combing through sludge water. Depends on amount of sludge present.
- Production processes with a target amount of output until the end of the current shift. The target usually comes out of production planning.
- Application of coating under hot temperature, with fixed number of times it needs to happen before some deadline.

.. list-table::
   :header-rows: 1
   :widths: 20 25 90

   * - Field
     - Example value
     - Description
   * - ``power``
     - ``"15kW"``
     - Nominal power of the load.
   * - ``duration``
     - ``"PT4H"``
     - Time that the load needs to lasts.
   * - ``optimization_direction``
     - ``"MAX"``
     - Objective of the scheduler, to maximize (``"MAX"``) or minimize (``"MIN"``).
   * - ``time_restrictions``
     - ``[{"start": "2015-01-02T08:00:00+01:00", "duration": "PT2H"}]``
     - Time periods in which the load cannot be scheduled to run.
   * - ``process_type``
     - ``"INFLEXIBLE"``, ``"SHIFTABLE"`` or ``"BREAKABLE"``
     - Is the load inflexible and should it run as soon as possible? Or can the process's start time be shifted? Or can it even be broken up into smaller segments?

You can review the current flex-model for processes in the code, at ``flexmeasures.data.schemas.scheduling.process.ProcessSchedulerFlexModelSchema``.

You can add new shiftable-process schedules with the CLI command ``flexmeasures add schedule``. Make sure to use the ``--scheduler ProcessScheduler`` option to use the in-built process scheduler.

.. note:: Currently, the ``ProcessScheduler`` uses only the ``consumption-price`` field of the flex-context, so it ignores any site capacities and inflexible devices.
