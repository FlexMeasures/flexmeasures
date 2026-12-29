.. _datamodel:

The FlexMeasures data model 
=============================

The data model being used in FlexMeasures is visualized here (click for larger version):

.. image:: https://raw.githubusercontent.com/FlexMeasures/screenshots/main/architecture/FlexMeasures-NewDataModel.png
    :target: https://raw.githubusercontent.com/FlexMeasures/screenshots/main/architecture/FlexMeasures-NewDataModel.png
    :align: center
..    :scale: 40%


Let's dive into some of the more crucial model types:


Assets
---------

Assets can represent physical objects (e.g. a car battery or an industrial machine) or "virtual" objects (e.g. a market).
In essence, an asset is anything on which you collect data, and therefore many assets have one or more sensors assigned.

Assets can also have a parent-child relationship with other assets.
So, you could model a building that contains assets like solar panels, a heat pump and EV chargers.

Here is an example of an asset with sub-assets:

.. mermaid::

    flowchart TD
        A[Grid] <--> B(Campus)
        B <--> C(Site 1)
        B <--> D(Site 2)

        C <--> E[PV]
        C <--> F[Battery]

        D <--> G[PV]
        D <--> H[Battery]
        D <--> I["Charge<br>Point"]

Asset belong to accounts (read more on accounts below).

Assets are often represented in other systems (e.g. IoT gateways / local EMS) with another ID. To link FlexMeasures' representation of assets with such external representations, you can store those IDs as `external_id`. 

About asset types
^^^^^^^^^^^^^^^^^

We model asset types explicitly. None are required for running FlexMeasures.
Some asset types have support in the UI (for icons, like a sun for ``"solar"``), and in the toy tutorial and test.

Some are used to select the scheduler (e.g. using ``"battery"`` or ``"one-way_evse"`` leads to using the storage scheduler).
However, in practice (for now), we default to storage scheduling for everything not typed "process" or "load" (as those would use the process scheduler).

You can add default types (and other useful things like data sources and user roles) by running ``flexmeasures add initial-structure``.
You can add your own types, which is useful for plugin logic (an example is the ``"weather station"`` type for a plugin that reads in weather forecasts). The CLI command for this is ``flexmeasures add asset-type``.

About attributes and their namespaces
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Assets and sensors have attributes: a JSON object for details and settings that have no field of their own.
A top-level key of the attributes can act as a namespace, grouping the details of one connector or plugin (for example, ``s2`` for an S2 connector).
Through the API, a client can read and update one namespace alone, with the ``namespace`` parameter of ``GET`` and ``PATCH`` on ``/api/v3_0/assets/<id>`` and ``/api/v3_0/sensors/<id>`` (e.g. ``?namespace=s2``).
Its ETag then covers only that namespace, so clients that each keep to their own namespace do not get in each other's way.

Every change to the attributes is recorded in the asset's audit log, per namespace (e.g. ``attributes.s2``), with its old and new value (an entry of over 500 characters is shortened in the middle).
So attributes are meant for fairly steady details and settings.
Values that change often (such as a state of charge or a status that changes many times a day) belong in sensors, as time series data.

Sensors
---------

A sensor depicts how data is collected in detail. Each sensor links to an asset.

For instance, an asset might have both a energy meter and a temperature reading.
You'd link two sensors to that asset and each sensor would have a unique **unit** (e.g. kWh and °C).

You can also tell FlexMeasures in what **timezone** your data is expected to be set, and what the **resolution** should be.
Then, FlexMeasures can try to convert incoming data to these specifications (e.g. if Fahrenheit readings come in, it converts them to Celsius).

A resolution is an ISO 8601 duration, either in time or in calendar units:

- ``PT15M``, ``PT1H`` or ``PT24H`` is a fixed amount of time.
- ``P1D``, ``P7D``, ``P1M`` or ``P1Y`` follows the calendar in the timezone of the sensor. A day starts at local midnight and lasts 23 or 25 hours when the clock changes, and months differ in length, too.

So use ``P1D`` for daily totals. Events of a sensor with a resolution of ``PT24H`` start an hour earlier or later on the local clock after a clock change.

The timezone of the sensor also matters if it records per hour or per minute, for example:
when its data is resampled to days, months or years, these start at midnight in the timezone of the sensor.
So choose the timezone of the place or market that the data is about.
If you change the timezone of a sensor that records per day, month or year, the data it already has keeps its moments in time, so it may no longer start at midnight.

A bit more intricate control is to describe when beliefs (see below) are known. You might get prices from a supplier, but the time you imported them is not the time they were known.
A market might have a publication date you want to adhere to. More information `in the timely-beliefs documentation <https://github.com/SeitaBV/timely-beliefs/blob/main/timely_beliefs/docs/timing.md/#beliefs-in-economics>`_.


Data sources
------------

We keep track of where data comes from, for better reporting, graphing and the status page (this is also an aspect of the timely-beliefs package).
A data source can be a FlexMeasures user, but also simply a named source from outside, e.g. a third-party API, where weather forecasts are collected from.

In FlexMeasures, data sources have a type. It is just a string which you can freely choose (we do not model them explicitly im the data model like Asset types).
We do support some types out of the box: "scheduler", "forecaster" "reporter", "demo script" and "user".

.. _beliefs_in_data_model:

Beliefs
---------

When we discussed sensors, we hinted at the care we took to model the event data well. We call each data point a "belief", as we not only store measurements ―
we also store forecasts, schedules and the like, many of which do not have a 100% truth value.

For a physical event, a horizon of 0 means the data point was known when the
event ended. A positive horizon means the data point was known in advance, and
a negative horizon means it was recorded after the event.

The `timely-beliefs package <https://github.com/SeitaBV/timely-beliefs>`_ helps us to model many aspects about data points, e.g. who claims to know that value,
when they said so and how certain they were. 

See :ref:`beliefs` for a detailed explanation of event time, belief time,
belief horizon, and the filters used to retrieve historical beliefs.

Each belief links to a sensor and a data source. Here are two examples:

- The power sensor of a battery, where we store the schedules, can have two sources: (1) the schedule itself (a data source of type "scheduler", representing how FlexMeasures created this data) and (2) the realized schedule, i.e. the measurements of how the battery responded (or not) to the schedule. The latter might have a data source of type "user" (who sent the measurements to FlexMeasures).
- A thermal demand sensor containing forecasts (data source of type "forecast", e.g. heating usage forecast sent to FlexMeasures or made by FlexMeasures) and measurements (sent into FlexMeasures, data source type "user").

See also :ref:`one_or_multiple_sensors` for guidance on when such beliefs are best recorded on one shared sensor and when separate sensors are preferable.


.. _projecting_scheduling_constraints:

Projecting scheduling constraints to a fixed resolution
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Schedulers operate on a fixed scheduling resolution, such as 15 minutes.
This means the optimization problem can enforce state-of-charge constraints only on the scheduling ticks implied by that resolution.
When a storage flex-model contains point-like ``soc-targets``, ``soc-minima`` or ``soc-maxima`` between two scheduling ticks, FlexMeasures projects those constraints onto the surrounding ticks instead of simply flooring them.

For an off-tick ``soc-target``, the target value is moved to the next scheduling tick as an exact target.
The previous tick receives lower and upper bounds that reflect how much the asset could still charge or discharge between the previous tick and the original target time.
For off-tick ``soc-minima``, both surrounding ticks receive lower bounds that preserve whether the requested minimum can still be reached.
For off-tick ``soc-maxima``, both surrounding ticks receive upper bounds with the same reachability logic.

The projection uses the ``consumption-capacity`` and ``production-capacity`` active at the relevant ticks.
If multiple projected lower bounds land on the same tick, the highest lower bound is kept.
If multiple projected upper bounds land on the same tick, the lowest upper bound is kept.
Because projection can introduce additional bounds and more complex combinations can become infeasible, FlexMeasures enables ``relax-soc-constraints`` automatically when off-tick SoC constraints are submitted (unless it was explicitly set to ``False``, which is respected with a logged warning).
When relaxation is enabled purely because of off-tick projection (rather than by the flex-context settings), the softening is scoped to the devices that actually use off-tick SoC constraints; other devices keep their hard SoC constraints.

The starting state of charge is projected as well: when ``soc-at-start`` is resolved from the ``state-of-charge`` field and the underlying measurement was taken at an off-tick time within the first scheduling interval, the SoC is assumed to hold until that time, and the next scheduling tick receives bounds reflecting how much the device can still (dis)charge after it.

Projection can be disabled per sensor by setting the ``floor_datetimes_to_resolution`` sensor attribute to ``False``.
In that case, off-tick point-like SoC constraints cannot be enforced on the scheduling ticks and are disregarded (with a logged warning).


.. _signs_of_power_beliefs:

About signs of power & energy values
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
In short: You can use any sign you want for power data.
What is recorded in the database is exactly as seen in UI charts.
But the scheduler in FlexMeasures needs to know how to apply the signs.
Let us explain.

When beliefs are about power or energy, the sign of the value is important. It indicates whether the asset is consuming or producing.
However, there is no universal standard for this. Some systems use positive values for production and negative values for consumption, while others do the opposite.

FlexMeasures doesn't enforce any perspective (we have a design philosophy of letting users model the system in their own way).

For example, users can create PV power data with positive values indicating production, and they can also create building power data with positive values indicating consumption.
We allow this because we want the UI to match what is in the database, and users often desire both of these datasets to be shown as positive values.
We assume that this is what users send in.

Note that, if forecasts are created, they will have the same sign as the original data.

For schedules, the sign of the power schedule (as :ref:`beliefs <beliefs>`) recorded in the database, and as seen in UI charts, is determined as follows:

- If the flex-model contains the ``sensor`` field, and that sensor has power units (e.g. kW), the ``"consumption_is_positive"`` attribute of the sensor is used to decide the sign of the recorded data.
  If `True`, consumption will be saved as positive, otherwise not. To clarify:
  - If the attribute is not defined, **by default, scheduled power is recorded with production as positive values** (and consumption as negative values).
  - To record scheduled power data with consumption as positive values, set ``sensor.attributes["consumption_is_positive"] = True``.
  - To record scheduled power data with production as positive values (already the default, but this makes it explicit), set ``sensor.attributes["consumption_is_positive"] = False``.
- If the flex-model contains the ``consumption`` field, scheduled power is recorded with consumption as positive values.
  The ``"consumption_is_positive"`` attribute of the referenced sensor is set automatically to ``True``.
- If the flex-model contains the ``production`` field, scheduled power is recorded with production as positive values.
  The ``"consumption_is_positive"`` attribute of the referenced sensor is set automatically to ``False``.

For scheduling *inputs*, the sign convention works the same way: the key name under which a sensor is referenced tells the scheduler how to read its data.
For example, sensors listed under the flex-context's ``inflexible-consumption`` field are read with consumption as positive values, and sensors listed under ``inflexible-production`` are read with production as positive values.
A sensor whose ``"consumption_is_positive"`` attribute explicitly contradicts the field it is listed under is rejected, to guard against accidental sign flips.
(Sensors listed under the deprecated ``inflexible-device-sensors`` field are still read according to their ``"consumption_is_positive"`` attribute.)

For guidance on when schedules should share a power sensor with measurements and forecasts, and when dedicated output sensors are preferable, see :ref:`one_or_multiple_sensors`.

The ``GET /api/v3_0/sensors/<id>/schedules/<uuid>`` endpoint supports three sign conventions via the ``sign-convention`` query parameter:

- ``consumption-positive`` (default): schedules are always returned with consumption as positive values and production as negative values.
- ``production-positive``: schedules are returned with production as positive values and consumption as negative values.
- ``wysiwyg`` (*what-you-see-is-what-you-get*): schedules are returned with the same sign as database values and as seen in the UI charts, indicating exactly what the scheduler stored.


.. _one_or_multiple_sensors:


Modeling measurements, forecasts and schedules on one or multiple sensors
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

A common modeling choice is whether measurements, forecasts and schedules for an asset should all be recorded on a single power sensor, or on separate sensors.

Using a single sensor is advisable when these data represent different beliefs about the same physical quantity at the same connection point.
In that case, keeping them on one sensor makes it explicit that measurements, forecasts and schedules all refer to the same events, and therefore should share the same unit, event resolution and sign convention.
Different origins of the data can still be distinguished through their data source.
Sensor references in flex-model/flex-context fields can filter by source, e.g. to point a field at forecast data only, even after a schedule has been written to the same sensor:

.. code-block:: json

   {"sensor": 3, "exclude-source-types": ["scheduler"]}

See :ref:`variable_quantities` for the full set of source filter options.

Using separate sensors is advisable when scheduled power should be modeled separately from measured or forecast power.
This can be useful when you want to avoid filtering by source in queries, when schedules should use a different sign convention, when they should be stored at a different resolution, or when the scheduled quantity has a different operational meaning from the measured quantity.

For storage scheduling, the ``consumption`` and ``production`` flex-model fields support this second approach by letting FlexMeasures write schedules to dedicated output sensors.
If both are defined, the scheduled power is split into its consumption and production parts.
If only one is defined, the full schedule is written to that sensor using the sign convention implied by that field.

In short: use one sensor when you want multiple sources to express beliefs about the same underlying events; use separate sensors when you want cleaner operational separation between measured, forecast and scheduled data.


Annotations
-----------

Annotations allow you to attach metadata and contextual information to accounts, assets, or sensors over specific time periods.
They are useful for marking important events, holidays, alerts, or any other information that helps understand your data.

Each annotation has:

- **Content**: Text describing the annotation (max 1024 characters)
- **Time range**: A start and end time for when the annotation applies
- **Type**: The category of annotation (see types below)
- **Belief time**: When the annotation was created or became known
- **Source**: Who or what created the annotation (e.g., a user or automated system)

**Annotation Types**

FlexMeasures supports several annotation types:

- **label**: General-purpose annotations, useful for marking specific periods with custom notes
- **holiday**: Public or organizational holidays that may affect energy usage patterns
- **alert**: Active warnings that require attention
- **warning**: Informational warnings about potential issues
- **error**: Markers for periods with data quality issues or system errors
- **feedback**: User feedback or notes about system behavior

**Use Cases**

Annotations are particularly useful for:

- Marking holidays that affect energy consumption patterns (used by forecasting algorithms)
- Documenting known data quality issues or sensor outages
- Recording maintenance windows or system changes
- Adding context to unusual patterns in your data
- Tracking alerts and their resolution status

**Creating Annotations**

Annotations can be created via:

- The :ref:`API <v3_0>` (see POST endpoints for accounts, assets, and sensors)
- The CLI command ``flexmeasures add annotation``
- The CLI command ``flexmeasures add holidays`` for automatic holiday import

**Viewing Annotations**

Annotations appear in:

- Individual sensor charts in the FlexMeasures UI
- API responses when querying chart data with annotation flags

More information, including code examples, is available in :ref:`annotations`.


Accounts & Users
----------------

FlexMeasures is a multi-tenant system. Each account should model an organization with multiple users.

Accounts "own" assets, and data of these assets are protected against anyone from a different account (unless a user has the ``admin`` role).

Accounts can "consult" other accounts. This depicts the real situation that some organizations are the consultants or advisors to many others.
They have certain rights, e.g. to read the data of their clients. That is useful for serving them.
If you are hosting FlexMeasures, and the organizations you serve with it use this feature, you are effectively running a B2B2B setup :)

Finally, accounts can be white-labelled. Each account can have a logo and a unique set of primary and secondary color. This will determine what users see in the UI when they log in as users of an account.
