.. _tut_toy_schedule_expanded:



Toy example II: Adding solar production, and a limit on the grid connection
============================================================================


So far we haven't taken into account any other devices that consume or produce electricity. The battery was free to use all available capacity (which was 500 kVA, both its own maximum charge/discharge rate, and the maximum grid capacity).

What if other devices will be using some of that capacity? Our schedules need to reflect that, so we stay within given limits.

We will now add solar production forecast data and then ask for a new schedule, to see the effect of solar production on the available headroom for the battery (when it plans to discharge).
When solar production is high, less battery output can be send to the grid, as the total site power (battery + solar) cannot exceed the ``site-power-capacity``.

How does it work?

- We will tell FlexMeasures to take the solar production into account (using the ``inflexible-production`` flex-context field).
- The battery's power capacity is not the limiting factor, but the `site-power-capacity` of the building (already a flex-context field, see :ref:`tut_toy_schedule`).
- The flows of the building's child assets are summed up on building level, and that constraint now will play a role.



Adding PV production forecasts
------------------------------

First, we'll create a new CSV file with solar forecasts (kW, see the setup for sensor 9 in part I of this tutorial) for tomorrow.

.. code-block:: bash

    $ TOMORROW=$(TZ=Europe/Amsterdam date --date="next day" '+%Y-%m-%d')
    $ echo "Hour,Price
    $ ${TOMORROW}T00:00:00,0
    $ ${TOMORROW}T01:00:00,0
    $ ${TOMORROW}T02:00:00,0
    $ ${TOMORROW}T03:00:00,0
    $ ${TOMORROW}T04:00:00,10
    $ ${TOMORROW}T05:00:00,30
    $ ${TOMORROW}T06:00:00,60
    $ ${TOMORROW}T07:00:00,100
    $ ${TOMORROW}T08:00:00,140
    $ ${TOMORROW}T09:00:00,170
    $ ${TOMORROW}T10:00:00,190
    $ ${TOMORROW}T11:00:00,210
    $ ${TOMORROW}T12:00:00,220
    $ ${TOMORROW}T13:00:00,210
    $ ${TOMORROW}T14:00:00,190
    $ ${TOMORROW}T15:00:00,170
    $ ${TOMORROW}T16:00:00,140
    $ ${TOMORROW}T17:00:00,100
    $ ${TOMORROW}T18:00:00,60
    $ ${TOMORROW}T19:00:00,30
    $ ${TOMORROW}T20:00:00,10
    $ ${TOMORROW}T21:00:00,0
    $ ${TOMORROW}T22:00:00,0
    $ ${TOMORROW}T23:00:00,0" > solar-tomorrow.csv

Then, we read in the created CSV file as beliefs data.
This time, different to above, we want to use a new data source (not the user) ― it represents whoever is making these solar production forecasts.
We create that data source first, so we can tell `flexmeasures add beliefs` to use it.
Setting the data source type to "forecaster" helps FlexMeasures to visually distinguish its data from e.g. schedules and measurements.

.. note:: The ``flexmeasures add source`` command also allows to set a model and version, so sources can be distinguished in more detail. But that is not the point of this tutorial. See ``flexmeasures add source --help``.

.. code-block:: bash

    $ flexmeasures add source --name "toy-forecaster" --type forecaster
    Added source <Data source 4 (toy-forecaster)>
    $ flexmeasures add beliefs --sensor ${FM_TOY_SOLAR_SENSOR_ID} --source 4 solar-tomorrow.csv --timezone Europe/Amsterdam
    Successfully created beliefs

Use the ID that ``flexmeasures add source`` prints.
It depends on the data sources made before: if you followed the previous sections, those are you as a user, the CLI reading in the prices, and the scheduler.

The one-hour CSV data is automatically resampled to the 15-minute resolution of the sensor that is recording solar production. We can see solar production in the `FlexMeasures UI <http://localhost:5000/sensors/9>`_:

.. image:: https://github.com/FlexMeasures/screenshots/raw/main/tut/toy-schedule/sensor-data-production.png
    :align: center

|

.. note:: The ``flexmeasures add beliefs`` command has many options to make sure the read-in data is correctly interpreted (unit, timezone, delimiter, etc). But that is not the point of this tutorial. See ``flexmeasures add beliefs --help``.


Trigger an updated schedule
----------------------------

Now, we'll reschedule the battery while taking into account the solar production (forecast) as an inflexible device.
This will have an effect on the available headroom for the battery, given the ``site-power-capacity`` limit discussed earlier.

The API and client examples use the IDs that the toy setup gives the battery (8) and solar (9) sensors, which it stored in ``FM_TOY_BATTERY_SENSOR_ID`` and ``FM_TOY_SOLAR_SENSOR_ID``; use those values if yours differ.

.. tabs::

    .. tab:: CLI

        .. code-block:: bash
            :emphasize-lines: 6

            $ flexmeasures add schedule \
                --sensor ${FM_TOY_BATTERY_SENSOR_ID} \
                --start ${TOMORROW}T07:00+01:00 \
                --duration PT12H \
                --soc-at-start 50% \
                --flex-context '{"inflexible-production": [{"sensor": '"${FM_TOY_SOLAR_SENSOR_ID}"'}]}' \
                --flex-model '{"soc-min": "50 kWh"}'
            New schedule is stored.
        
    .. tab:: API

        Example call: `[POST] http://localhost:5000/api/v3_0/sensors/8/schedules/trigger <../api/v3_0.html#post--api-v3_0-sensors-id-schedules-trigger>`_ (update the start date to tomorrow):

        .. code-block:: json
            :emphasize-lines: 8-10

            {
                "start": "2025-11-11T07:00+01:00",
                "duration": "PT12H",
                "flex-model": {
                    "soc-at-start": "225 kWh",
                    "soc-min": "50 kWh"
                },
                "flex-context": {
                    "inflexible-production": [{"sensor": 9}]
                }
            }

        .. note:: 
            The API returns a **202 Accepted** response containing a ``job`` field.
            Use this UUID to monitor the job status via :ref:`api_background_jobs`.

    .. tab:: FlexMeasures Client

        Using the `FlexMeasures Client <https://pypi.org/project/flexmeasures-client/>`_:

        .. code-block:: bash

            pip install flexmeasures-client

        .. code-block:: python
            :emphasize-lines: 19-21

            import asyncio
            from datetime import date, timedelta
            from flexmeasures_client import FlexMeasuresClient as Client

            async def client_script():
                client = Client(
                    email="toy-user@flexmeasures.io",
                    password="toy-password",
                    host="localhost:5000",
                )
                schedule = await client.trigger_and_get_schedule(
                    sensor_id=8,  # Battery power (sensor ID)
                    start=f"{(date.today() + timedelta(days=1)).isoformat()}T07:00+01:00",
                    duration="PT12H",
                    flex_model={
                        "soc-at-start": "225 kWh",
                        "soc-min": "50 kWh",
                    },
                    flex_context={
                        "inflexible-production": [{"sensor": 9}],  # solar production
                    },
                )
                print(schedule)
                await client.close()

            asyncio.run(client_script())


We can see the updated scheduling in the `FlexMeasures UI <http://localhost:5000/sensors/8>`_:

.. image:: https://github.com/FlexMeasures/screenshots/raw/main/tut/toy-schedule/sensor-data-charging-with-solar.png
    :align: center

|

The `graphs page for the battery <http://localhost:5000/assets/6/graphs>`_ now shows the solar data, too:

.. image:: https://github.com/FlexMeasures/screenshots/raw/main/tut/toy-schedule/asset-view-with-solar.png
    :align: center

|

Though this schedule is quite similar, we can see that it has changed from `the one we computed earlier <https://raw.githubusercontent.com/FlexMeasures/screenshots/main/tut/toy-schedule/asset-view-without-solar.png>`_ (when we did not take solar into account).

First, during the sunny hours of the day, when solar power is being send to the grid, the battery's output (at around 9am and 11am) is now lower, as the battery shares the ``site-power-capacity`` with the solar production. In the evening (around 7pm), when solar power is basically not present anymore, battery discharging to the grid is still at its previous levels.

Second, charging of the battery is also changed a bit (around 10am), as less can be discharged later.

Moreover, we can use reporters to compute the capacity headroom (see :ref:`tut_toy_schedule_reporter` for more details). The image below shows that the scheduler is respecting the capacity limits.

.. image:: https://github.com/FlexMeasures/screenshots/raw/main/tut/toy-schedule/sensor-data-headroom-pv.png
    :align: center

|

In the case of the scheduler that we ran in the previous tutorial, which did not yet consider the PV, the discharge power would have exceeded the headroom:

.. image:: https://github.com/FlexMeasures/screenshots/raw/main/tut/toy-schedule/sensor-data-headroom-nopv.png
    :align: center

|

.. note:: You can add arbitrary sensors to a chart using the asset UI or the attribute ``sensors_to_show``. See :ref:`view_asset-data` for more.

A nice feature is that you can check the data connectivity status of your building asset. Now that we have made the schedule, both lamps are green. You can also view it in `FlexMeasures UI <http://localhost:5000/assets/5/status>`_:

.. image:: https://github.com/FlexMeasures/screenshots/raw/main/tut/toy-schedule/screenshot_building_status.png
    :align: center

|


We hope this part of the tutorial shows how to incorporate a limited grid connection as well as other energy data streams rather easily with FlexMeasures.

This tutorial showed a quick way to add an inflexible generator (like solar power) and a grid connection.
In :ref:`tut_v2g`, we will temporarily pause giving you tutorials you can follow step-by-step. We feel it is time to pay more attention to the power of the flex-model, and illustrate its effects.
