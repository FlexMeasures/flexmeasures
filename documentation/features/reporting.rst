.. _reporting:

Reporting
============

FlexMeasures feeds upon raw measurement data (e.g. solar generation) and data from third parties (e.g. weather forecasts).

However, there are use cases for enriching these raw data by combining them:

- Pre-calculations: For example, from a tariff and some tax rules we compute the real financial impact of price data.
- Post-calculations: To be able to show the customer value, we regularly want to compute things like money or CO₂ saved.

These calculations can be done with code, but there'll be many repetitions. 

We added an infrastructure that allows us to define computation pipelines and CLI commands for developers to list available reporters and trigger their computations regularly:

- ``flexmeasures show reporters``
- ``flexmeasures add report``

Reports can be queued for asynchronous processing with ``flexmeasures add report --as-job``.
Run ``flexmeasures jobs run-worker --queue reporting`` to process these jobs. A one-off report
can also be queued through ``POST /api/v3_0/assets/<id>/reports/trigger``. The caller needs read
access to every input and configuration sensor and permission to record data on each output;
outputs are limited to the asset in the URL and its descendants.

The reporter classes we are designing are using pandas under the hood and can be sub-classed, allowing us to build new reporters from stable simpler ones, and even pipelines. Remember: re-use is developer power!

We believe this infrastructure will become very powerful and enable FlexMeasures hosts and plugin developers to implement exciting new features.

Below are two quick examples, but you can also dive deeper in :ref:`tut_toy_schedule_reporter`.


Example: solar feed-in / self-consumption delta 
------------------------------------------------

So here is a glimpse into a reporter we made - it is based on the ``AggregatorReporter`` (which is for the combination of any two sensors).
This simplified example reporter basically calculates ``pv - consumption`` at grid connection point.
This tells us how much solar power we fed back to the grid (positive values) and/or the amount of grid power within the overall consumption that did not come from local solar panels (negative values).

This is the configuration of how the computation works:

.. code-block:: json
    
    {
        "method" : "sum",
        "weights" : {
            "pv" : 1.0,
            "consumption" : -1.0
        }
    }

This parameterizes the computation (from which sensors does data come from, which range & where does it go):

.. code-block:: json
    
    {
        "input": [
            {
                "name" : "pv",
                "sensor": 1,
                "source" : 1,
            },
            {
                "name" : "consumption",
                "sensor": 1,
                "source" : 2,
            }
        ],
        "output": [
            {
                "sensor": 3,
            }
        ],
        "start" : "2023-01-01T00:00:00+00:00",
        "end" : "2023-01-03T00:00:00+00:00",
    }

.. note::
    In addition to filtering by specific data source IDs (``source`` / ``sources``), reporter input data can be filtered using:

    - ``source-types``: list of source type names to include (e.g. ``["forecaster", "scheduler"]``)
    - ``exclude-source-types``: list of source type names to exclude
    - ``source-account``: list of organisation IDs, to include only data from sources belonging to those organisations (a data source belongs to the organisation it records for, whether a user or a forecaster, scheduler or reporter recorded the data: see :ref:`data_source_filters`)

    These correspond to the same filters available on ``Sensor.search_beliefs``.

.. note::
    The fields of an input entry are spelled in kebab-case, such as ``source-types`` and ``most-recent-beliefs-only``.
    So are the other fields of a report's parameters, such as ``check-output-resolution`` and ``belief-horizon``,
    and the fields of the configs of the ``PandasReporter`` (such as ``required-input`` and, in its transformations, ``df-input``) and of the ``ProfitOrLossReporter`` (such as ``loss-is-positive``).
    Up to v1.1, they were spelled in snake_case (``source_types``), which is still accepted for the fields they had then, so existing reports and automations keep working.
    The prices of the ``ProfitOrLossReporter`` were also renamed, to the names the flex-context uses: ``consumption_price_sensor`` is now ``consumption-price`` and ``production_price_sensor`` is now ``production-price``, each taking a sensor reference, such as ``{"sensor": 1}``. A bare sensor ID is still accepted.
    Such a price reference can filter by source, with ``source-types``, ``exclude-source-types``, ``sources`` and ``source-account``, as an input entry can: for instance, ``{"sensor": 1, "exclude-source-types": ["forecaster"]}`` computes the costs without forecast prices.
    Two input fields were also renamed, to the names report parameters and sensor references use for the same filter: ``belief_time`` is now ``prior``, and ``source_account_ids`` is now ``source-account``.
    Parameters, a config or an input entry giving a field in both spellings are refused.

.. note::
    An input entry can also clean the readings it asks for, before the report is computed, with the same ``lower``, ``upper`` and ``snap`` fields a forecaster's regressors and a flex-config sensor reference take (see :ref:`data_cleaning_on_input`).
    This helps where a sensor records the occasional implausible value — a spike, or an error sentinel such as ``-9999`` — that would otherwise end up in the report:

    .. code-block:: json

        {
            "input": [{"sensor": 1, "lower": "0 kW", "snap": {"0 kW": ["0 kW", "0.1 kW"]}}]
        }

    Snapping runs before clipping. Bounds without a unit are read in the unit of the sensor the input names, and bounds with a unit must be convertible to it, which is checked when the report is set up rather than when its data is read.


Example: the measured aggregate of a device group
---------------------------------------------------

A site that is scheduled has already described its topology in its flex-config:
which devices sit behind which piece of shared equipment (their ``group``), which sensor records each of them,
which sign means consumption or production, and which sensor a group's aggregate belongs on.
The ``AggregatorReporter`` can report the *measured* aggregate of such a group, so the report needs no topology of its own
and cannot drift from the one the scheduler uses.

Take a farm whose PV sits on two installations:

.. code-block:: text

    Farm (site, asset 1)
    └── PV (asset 2)                  sensor 21 "PV production", MW, 15 min   <- the aggregate
        ├── Roof PV (asset 3)         sensor 31 "power", kW, 15 min
        └── Carport PV (asset 4)      sensor 41 "power", MW, 1 hour

The flex-models stored on those assets are all the topology there is:

.. code-block:: json

    {"inflexible-production" : {"sensor" : 31}, "group" : {"asset" : 2}}

.. code-block:: json

    {"inflexible-production" : {"sensor" : 41}, "group" : {"asset" : 2}}

.. code-block:: json

    {"production" : {"sensor" : 21}}

The report's configuration then names only the group:

.. code-block:: json

    {
        "group" : {"asset" : 2}
    }

And its parameters only the period, with a belief horizon of zero to ask for realized values rather than forecasts:

.. code-block:: json

    {
        "start" : "2026-06-01T00:00:00+02:00",
        "end" : "2026-06-02T00:00:00+02:00",
        "belief-horizon" : "PT0H"
    }

With the roof measuring 400 kW and the carport 0.15 MW, sensor 21 receives 0.55 MW for every quarter-hour:
the roof's kilowatts are converted to megawatts, and the carport's hourly values are carried across each quarter of their hour.
Adding a third installation means adding one flex-model entry with ``"group": {"asset": 2}``;
the scheduler and this report both pick it up, with nothing to keep in sync.

The ``AggregatorReporter`` reads each input over the report's own period and up to its own ``prior`` or ``belief-horizon``, taking one belief per event,
so an input entry for it cannot set ``event-starts-after``, ``event-ends-before``, ``prior``, ``horizons-at-most`` or ``one-deterministic-belief-per-event``.

**Groups of groups.** A group's entry may itself join another group, which makes the groups a tree.
A report over an outer group reaches the devices behind it, not the inner groups' own aggregate sensors:

.. code-block:: text

    Street (a group)                  sensor 11 "street PV", MW
    └── House (a group of the street) sensor 21 "house total", MW
        ├── House PV                  sensor 31 "power", kW
        └── House heat pump           sensor 41 "power", kW

.. code-block:: json

    {"group" : {"asset" : <house>}}

.. code-block:: json

    {"group" : {"asset" : <street>}, "consumption" : {"sensor" : 21}}

.. code-block:: json

    {"inflexible-production" : {"sensor" : 31}, "group" : {"asset" : <house>}}

.. code-block:: json

    {"inflexible-consumption" : {"sensor" : 41}, "group" : {"asset" : <house>}}

Reporting the street aggregates sensors 31 and 41, with the heat pump's consumption subtracted from the
PV's production because the street records its aggregate under ``production``.
Sensor 21 is the house's aggregate rather than a device, so it is not read, and no value is counted twice.

**Narrowing a group.** A group is a piece of equipment, so it holds everything behind it.
To report a category instead, filter its members:

.. code-block:: json

    {
        "group" : {"asset" : <street>},
        "members" : {"asset-type" : "solar"}
    }

That reports all the PV on the street, reaching into each house.
The asset type says what a device *is*, which does not change when the way it is modelled changes,
so a PV installation that later becomes curtailable stays in the aggregate.

**Where members may sit.** A device joins a group through its flex-model entry, not through where it sits in the tree,
so a group's members are looked for anywhere below the site, exactly as a scheduler of that site counts them.
A PV installation hanging directly off the site, with ``"group": {"asset": <street>}``, is part of the street's aggregate.

**Members that count for a share.** A device may belong to a group for a share of its power only, such as a three-phase device on one phase of a connection (see :ref:`several_groups`).
A report over the group then counts that share of what the device measured, so it matches the group's schedule.
The report's data source records the shares next to the members, in ``resolved-shares``.
That assumes the device spreads its power as configured; to know the actual load of a phase, measure that phase.

**Units and resolutions.** Values are converted to the unit of the output sensor at each sensor's *own* resolution,
before being resampled to the output's resolution.
That order matters for a conversion between a stock and a flow: a sensor recording 1 kWh every quarter of an hour is recording 4 kW,
and treating its data as though it were hourly would report a quarter of the real power.
Resampling then follows the quantity: an energy adds up over a longer event where a power averages over it,
and a power recorded hourly holds through its hour when the output is finer.
A sensor whose quantity the output sensor cannot express, such as a temperature onto a power sensor, is reported as an error
rather than being added up.

**Gaps.** A report aggregates whatever reported, so a meter that stops reporting does not take the whole aggregate down with it.
In a report over a ``group``, an event that some members did not report is recorded under a data source of its own,
whose ``missing-members`` names them, so a partial aggregate can always be told apart from a complete one.
Once the missing data arrives, the next report that covers the event records the complete aggregate, which then takes precedence.
So let a recurring report reach back further than its slowest member lags behind, for instance with a ``start-offset``.
The asset's status page shows a yellow light for an aggregate that still leaves out members once it would count as stale, and links to them.
Set ``skip-missing`` to ``false`` to report an event only when every sensor reported it.
An event that *no* sensor reported is left out either way, and so is a gap when resampling,
because an hour in which nothing was measured is not an hour in which nothing flowed.

**A flex-config the report cannot read.** Resolving a group means reading the whole site's flex-config, so an invalid flex-model entry
anywhere on the site stops the report, even on a device outside the group — a scheduler of that site would fail on it too.
The error says so, and names the asset whose entry does not validate.


Example: the forecast of a community, summed from its houses' forecasts
-------------------------------------------------------------------------

The ``AggregatorReporter`` saves each event under a data source whose type follows the data that went into it, per event:

- if any of its inputs came from a ``forecaster``-type source, the event is a forecast, saved under a ``forecaster``-type source;
- otherwise, if any came from a ``scheduler``-type source, it is a schedule, saved under a ``scheduler``-type source;
- otherwise it is a report, saved under a ``reporter``-type source. Any other type of source, such as a user's or a script's, counts as a measurement.

A forecaster predicts and a scheduler prescribes, while a reporter only derives, so a sum takes over the claim its inputs make: a sum that includes a forecast is a forecast.
No configuration is needed for this. With the reporter's configuration

.. code-block:: json

    {
        "method" : "sum"
    }

and parameters that read only the forecasts of each house

.. code-block:: json

    {
        "input": [
            {"sensor": 11, "source-types": ["forecaster"]},
            {"sensor": 12, "source-types": ["forecaster"]}
        ],
        "output": [
            {"sensor": 10}
        ],
        "start" : "2026-11-01T00:00:00+01:00",
        "end" : "2026-11-02T00:00:00+01:00"
    }

the community's forecast on sensor 10 is saved under a source of type ``forecaster``.
It then counts as a forecast wherever data is filtered by source type:
the UI labels it as a forecast, a sensor reference in a flex-config with ``"source-types": ["forecaster"]`` finds it,
and a forecast of sensor 10 is not trained on it (see :ref:`forecasting`).

Summing the houses' measurements instead saves the sum as a report, as before.
Where a house's forecast is missing for some event, the sum of that event is made of the other inputs only, so it takes their type.
If you would rather have a report with a gap than a forecast, leave forecasts out of the inputs.

.. note::

   A forecast of sensor 10 leaves out forecasters only when its config has no ``"auto"`` entry saying which sources of sensor 10 to train on.
   Such an entry replaces that default, so add ``"exclude-source-types": ["forecaster"]`` to it, if its other filters would let the community's forecast in.

.. note::

   Sums of forecasts saved before FlexMeasures v1.2 are under a ``reporter``-type source, so a forecast of their sensor still trains on them.
   Delete them, for instance with ``flexmeasures delete beliefs --source <id>``, and compute them again to have them saved as forecasts.

A data source's type says what its data counts as, and its data generator says what computed it, which need not be of the same kind:
the community's forecast above is saved under a ``forecaster``-type source by an ``AggregatorReporter``.
To list the sources a data generator computed under, whatever their type, use the ``data-generator`` filter of ``GET /api/v3_0/sources``,
which matches the class name case-insensitively and includes its subclasses.
For instance, ``data-generator=AggregatorReporter`` lists only the sums, and ``data-generator=Reporter`` every report.
Such a source stores a reporter, not a forecaster, so use it to set up a report, for instance with ``flexmeasures add report --source <id>``;
the forecasting CLI, API and automations don't accept it.


.. _pandas_reporter_source_types:

Example: a retail tariff from known prices, filled with forecasts
--------------------------------------------------------------------

The ``PandasReporter`` saves its report under a ``reporter``-type source, whatever it read, unless it is told otherwise.
There are two ways to do so.

**Per report.** With ``"derive-source-type": true`` in the report's parameters, the type follows the inputs, as for the ``AggregatorReporter``, but for the report as a whole:

- if any input read beliefs from a ``forecaster``-type source, the report is a forecast, saved under a ``forecaster``-type source;
- otherwise, if any input read beliefs from a ``scheduler``-type source, it is a schedule, saved under a ``scheduler``-type source;
- otherwise it is a report, saved under a ``reporter``-type source.

This looks at the sources of the beliefs the inputs actually read, not at how the transformations combine them, nor at the inputs' filters:
an input asking for forecasts in a period that has none does not make the report a forecast.

.. note::

   ``derive-source-type`` is off by default in FlexMeasures v1.3, and will be on by default from v1.4.
   A report computed from forecasts then starts being saved under a ``forecaster``-type source,
   so flex-contexts and sensor references filtering on ``"source-types": ["reporter"]`` would stop finding it.
   To keep a report under its ``reporter``-type source, set ``"derive-source-type": false`` in its parameters.
   The flag is a parameter, not part of the reporter's configuration, so switching it does not change which reporter computed the report:
   reports saved under a ``reporter``-type source stay under the same source as before,
   those derived from forecasts or schedules are saved under a source of that type with the same configuration, and earlier reports stay where they are.

**Per event.** A report that combines firm and forecast inputs per event is a forecast only where it took a forecast.
Take a retail tariff, which fills the gaps in the known day-ahead prices with price forecasts, so that one sensor holds the best tariff available for every hour:
tomorrow's tariff comes from known prices, and the days after from forecasts.
The forecasts are read for all of these days, so judging by what was read would make all of it a forecast.
Which events took a forecast can't be told in general, as transformations can shift, resample and mask their data,
so the reporter's configuration says it, with a boolean frame of its own, named in the output's ``source-type-from``:

.. code-block:: json

    {
        "required-input": [{"name": "known-price"}, {"name": "price-forecast"}],
        "required-output": [{"name": "tariff", "source-type-from": "is-forecast"}],
        "transformations": [
            {"df-input": "known-price", "df-output": "tariff", "method": "combine_first", "args": ["@price-forecast"]},
            {"df-input": "tariff", "df-output": "tariff", "method": "multiply", "args": [1.21]},
            {"df-input": "known-price", "df-output": "is-forecast", "method": "reindex_like", "args": ["@tariff"]},
            {"df-input": "is-forecast", "df-output": "is-forecast", "method": "isna"}
        ],
        "droplevels": true
    }

with parameters reading the known prices and the forecasts from the same sensor:

.. code-block:: json

    {
        "input": [
            {"name": "known-price", "sensor": 1, "source-types": ["market", "user"]},
            {"name": "price-forecast", "sensor": 1, "source-types": ["forecaster"]}
        ],
        "output": [{"name": "tariff", "sensor": 2}]
    }

The tariff of an hour without a known price is saved under a ``forecaster``-type source, and the others under the ``reporter``-type source.
The known prices only cover the hours that have one, so they are reindexed like the tariff before ``isna`` tells the hours without one:
the frame has to hold a boolean for every event of its output, or the report is refused.
An output naming such a frame needs no ``derive-source-type``, which it overrides.

Such a report cannot have a ``belief-horizon`` in its parameters.
That records each result as known a fixed time before the end of its event, whenever the report ran,
so a forecast tariff and the known tariff that later replaces it would count as known at the same time, and the forecast could keep being used.
Without it, each result is recorded as known when the report ran, and the known tariff replaces the forecast one.
Use ``belief-horizon`` for reports computed afterwards from measurements, for instance over last year, whose results should count as known at the time rather than only today.

Both sources belong to the same reporter and configuration, so the report can be set up again from either, for instance with ``flexmeasures add report --source <id>``,
and ``data-generator=PandasReporter`` lists both.


Example: Profits & losses
---------------------------

A report that should cover a use case right off the shelf for almost everyone using FlexMeasures is the ``ProfitOrLossReporter`` ― a reporter to compute how profitable your operation has been.
Showing the results of your optimization is a crucial feature, and now easier than ever.

First, reporters can be stored as data sources, so they are easy to be used repeatedly and the data they generate can reference them.
Our data source has ``ProfitOrLossReporter`` as model attribute and these configuration information stored on its ``attribute`` defines the reporter further (the least a ``ProfitOrLossReporter`` needs to know is a price): 

.. code-block:: json

    {
      "data_generator": {
        "config": {
          "consumption-price": {"sensor": 1}
        }
      }
    }

And here are more excerpts from the tutorial mentioned above.
Here we configure the input and output:

.. code-block:: bash
    
    $ echo "
      {
          'input' : [{'sensor' : 4}],
          'output' : [{'sensor' : 9}]
      }" > profitorloss-parameters.json

The input sensor stores the power/energy flow, and the output sensor will store the report. Recall that we already provided the price sensor to use in the reporter's data source.
 

.. code-block:: bash

    $ flexmeasures add report\
      --source 6 \
      --parameters profitorloss-parameters.json \
      --start-offset DB,1D --end-offset DB,2D

Here, the ``ProfitOrLossReporter`` used as source (with Id 6) is the one we configured above.
With the offsets, we control the timing ― we indicate that we want the new report to encompass the day of tomorrow (see Pandas offset strings).

The report sensor will now store all costs which we know will be made tomorrow by the  schedule.

.. _automating_reports:

Automating reports
--------------------

Instead of computing reports one at a time, you can set up an *automation*: a recurring task defined on an asset, which queues reporting jobs on a cron schedule.
See :ref:`automations`.


.. _report_templates:

Report templates
--------------------

FlexMeasures ships with prepared report templates: ready-made report definitions (a reporter class, a complete reporter config and a parameters skeleton),
so you don't have to author a report definition from scratch. List them with:

.. code-block:: bash

    $ flexmeasures show report-templates

    Name                    Reporter              Description
    ----------------------  --------------------  -----------------------------------------------------------------------------------------------------------------------
    aggregate-sensors       AggregatorReporter    Aggregate several power or energy sensors into one total, summing them, or subtracting those weighted -1.
    clipped-values          PandasReporter        Sensor values clipped to a valid range, with out-of-range values pulled to the nearest bound.
    daily-energy            PandasReporter        Daily energy total from a single power or energy sensor.
    dynamic-tariff          PandasReporter        Dynamic electricity tariff, from the day-ahead price plus the energy tax and a supplier surcharge, with VAT added.
    energy-costs            ProfitOrLossReporter  Energy costs over the reporting window, from a power/energy sensor and a consumption price sensor (costs are positive).
    meter-readings-to-flow  PandasReporter        Flow per interval from the readings of a cumulative meter, with implausible flows left out.
    regularise              PandasReporter        Irregular sensor readings put on a regular grid, interpolating between the readings around each grid point.
    self-consumption        PandasReporter        Share of produced energy consumed on-site, from a production and a consumption sensor.
    valid-range             PandasReporter        Sensor values within a valid range, with out-of-range values left out.

Print a template in full (e.g. to pipe it to a file and edit it):

.. code-block:: bash

    $ flexmeasures show report-templates --name self-consumption > self-consumption.yml

In a template's parameters skeleton, you fill in your own sensors by replacing the ``FILL_IN`` placeholders
(a clear validation error points out any placeholders you left unfilled).
A placeholder usually stands for one of your sensor IDs, but a template can leave another value to you as well,
such as the bounds of the valid range in ``clipped-values``.
The templates also recommend a rolling reporting window (``start-offset``/``end-offset`` fields, reporting on the previous day), for recurring use.

You can pass a template directly to ``flexmeasures add report`` or ``flexmeasures add automation --type reporting`` with the ``--template`` option.
The template then acts as defaults: an explicitly given ``--reporter`` and any top-level keys in your ``--config``/``--parameters`` files override it,
and if you provide any timing fields yourself (``start``/``end``/offsets, in the parameters or as CLI options), the template's recommended timing fields are dropped.
An automation only takes offsets, though: a fixed ``start`` or ``end`` would have every run report on the same period, so it is refused (see :ref:`automations`).
Do not combine ``--template`` with ``--source``: an existing source already determines the reporter and its stored configuration.
The self-consumption ratio is undefined for a reporting period without production, so the template leaves that period's value missing instead of reporting 0% or 100%.
For example, this sets up a daily self-consumption report in which only the sensors needed to be filled in:

.. code-block:: bash

    $ echo "
      input:
        - name: production
          sensor: 1
        - name: consumption
          sensor: 2
      output:
        - name: self-consumption
          sensor: 3
      " > parameters.yml
    $ flexmeasures add automation --asset 3 --name "Daily self-consumption report" \
        --cron "0 1 * * *" --type reporting --template self-consumption --parameters parameters.yml

In the UI, the same report can be set up from the *New automation* form on the asset's *Automations* page.
Choose the type ``reporting`` and a report template, and the form lays out one field per placeholder:
a sensor search for each sensor, listing the sensors on that asset first, and a number input for any other value, such as a bound (a decimal comma counts as a point).
Each sensor search only offers sensors in a unit that fits the field, as the template's ``form`` block says:
a unit to convert to (``kW`` also offers sensors in ``MW`` or ``kWh``) or a dimension (such as ``energy price``, in any currency),
and, for sensors that have to share a unit, such as the input and output of ``clipped-values``, the unit of the sensor picked first.
The recommended rolling window is filled in, and can be changed, but not left out.
For ``aggregate-sensors``, *Add input* adds another sensor to the sum, and each input has a weight next to it: 1 adds the sensor, and -1 subtracts it.
The form refuses to create the automation while a field is still empty, and so does the API (``POST /api/v3_0/assets/<id>/automations``).
To edit a template beyond its placeholders, *Edit as JSON instead* copies it, as filled in so far, into the fields that define a report by hand.
The templates themselves can be listed with ``GET /api/v3_0/report-templates``, which also describes each placeholder.
