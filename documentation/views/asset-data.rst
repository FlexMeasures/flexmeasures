.. _view_asset-data:

*********************
Assets  
*********************

The asset page is divided into different views. The default selection is the "Context" view. The views are:

.. contents::
    :local:
    :depth: 1

|


.. _view_asset_context:

Context page
-------------------


On the context page, you see the asset in its structure (with its parent and children, if they exist), or its location on a map.
In addition, you can do the following:

- Click the "Show sensors" button to view the list of the sensors associated with the asset.
- Click "Edit flex-context" to edit the flex-context of the asset.
- Click the "Add child asset" button to add a child to the current asset.
- Set a given page as default by clicking the checkbox on the top right of the page.

.. image:: https://github.com/FlexMeasures/screenshots/raw/main/screenshot_asset_context.png
    :align: center
..    :scale: 40%

|


Show sensors
^^^^^^^^^^^^
The sensors associated with the asset are shown in a list. 

.. image:: https://github.com/FlexMeasures/screenshots/raw/main/screenshot_asset_sensors.png
    :align: center
..   :scale: 40%

|


Editing an asset's flex-context
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^


Per asset, you can set fields in :ref:`the flex-context <flex_context>`, which will influence how scheduling works on this asset. The flex context dialogue allows you to define either fixed values or sensors (for dynamic values / time series). Initially, no fields are set.

.. image:: https://github.com/FlexMeasures/screenshots/raw/main/screenshot-asset-editflexcontext.png
    :align: center
..    :scale: 40%

|


Creating a new child asset
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

From the context page, you can create a new child asset (you can also get there from the properties page, actually).
There are to ways to do that.

A simple asset form, including a map selector:

.. image:: https://github.com/FlexMeasures/screenshots/raw/main/screenshot_asset_new.png
    :align: center
..    :scale: 40%

|

You can also copy an existing asset, including its child assets, sensors and flex-config.
The automations on the copied assets come along, pointed at the copied sensors, but switched off and without any run history,
so you can go through them and try them out before you let them run.
An automation that cannot be copied safely, for instance because it reads a sensor that you or the receiving organisation cannot read,
is left out and reported, while the rest of the copy goes ahead.
Schedule automations are left out for now: their parameters point at sensors in ways a copy cannot follow.
You can search for the asset you want to copy:

.. image:: https://github.com/FlexMeasures/screenshots/raw/main/screenshot_asset_copy.png
    :align: center
..    :scale: 40%

|

.. _view_asset_graphs:

Graphs page
-----------

The graph page is a separate page that shows data (measurements/forecasts) which are relevant to the asset.

.. image:: https://github.com/FlexMeasures/screenshots/raw/main/screenshot_asset_graphs.png
    :align: center
..    :scale: 40%

|

Editing the graphs dashboard
^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Click the "Edit Graph" button to open the graph editor.

Use the "Add Graph" button to create graphs. For each graph, you can select one or more sensors, from all available sensors associated with the asset, including public sensors, and add them to your plot.

In addition, you can add an asset's flex-config to the graph, whether the value is a sensor or a fixed value (e.g. `[{"title":"Power","plots":[{"sensor":2}]},{"title":"Costs","plots":[{"sensors":[5,6]}]}]`).

Finally, it is possible to set custom titles for any graph by clicking on the "edit" button right next to the default or current title.

.. image:: https://github.com/FlexMeasures/screenshots/raw/main/screenshot-asset-editgraph.png
    :align: center
..    :scale: 40%

|

Internally, the asset has a `sensors_to_show` field, which controls which sensor data appears in the plot. This can also be set by a script or through the API. 
The accepted format is a dictionary with a graph title followed by a plot containing sensors or asset flex-config reference (e.g. `[{"title":"Power","plots":[{"sensor":2}]},{"title":"Costs","plots":[{"sensor":5},{"asset":10,"flex-model":"soc-min"},]}]`).
As long as no graphs have been chosen for an asset, its `sensors_to_show` is not set (`null`), and two of its sensors are shown as suggested graphs: in one graph if they share a unit, or in a graph each if not.
The "Edit Graphs" dialogue then starts from these suggested graphs, and only saves them once you edit them.
An empty list (`[]`), which you get by removing every graph and saving, shows no graphs.
To go back to suggested graphs, click "Use suggested graphs" under the graphs in the "Edit Graphs" dialogue, or set `sensors_to_show` to `null` through the API.


Showing daily KPIs
^^^^^^^^^^^^^^^^^^^^^^

It is possible to also show daily KPIs (key performance indicators) on the graph page. 
For an impression, see the screenshot below.

.. image:: https://github.com/FlexMeasures/screenshots/raw/main/screenshot-KPIs.png
    :align: center
..    :scale: 40%

|

Currently, this supports only a daily resolution (which fits the date picker on the graph page, where you pick date ranges).

So you will need a sensor with daily resolution (probably generated with FlexMeasures' reporting tooling).
From this data, you can display summed totals, means, max or min values (the image above shows two KPIs with totals).

The function is applied to one value per event.
Where several data sources reported the same event, the value is the one from the latest source version, and from the most recent belief within that, rather than each source's value in turn.
The chart beside the KPI still draws every source, so it can show more points than the KPI counted.

We aim to support a graphical tool to edit these KPIs in the future.
For now, you can set them by editing the asset's `kpi_sensors_to_show` field in the properties page, which will validate that the format is correct and tell you what to change. Read more about the format below.

Internally, the asset has a ``sensors_to_show_as_kpis`` field, which controls which sensor data appears in the KPI widgets.
This can also be set by a script. The accepted format is a list of dictionaries with a KPI title, a sensor ID and the function to use on the data (one of "sum", "mean", "max", "min").
An example would be:

.. sourcecode:: python

    [
        {"title": "My KPI", "sensor": 2, "function": "sum"},
        {"title": "Raw Power KPI", "sensor": 3, "function": "sum"}
    ]



.. _view_replay:

Replaying how data became known
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The play button beside the graphs replays the selected period as it unfolded:
a vertical ruler moves through belief time, and the graphs show only the data that was known at the ruler's position.
That makes it easy to see how forecasts and schedules were revised over time.

Two settings below the play button control the replay:

- **Step** sets how far belief time moves when stepping with the ``n`` and ``b`` keys.
  By default (*Auto*), it follows how often new data was recorded, such as every 15 minutes for a forecast that is renewed every 15 minutes,
  rounded down to a step that fits a whole number of times in an hour or a day.
  While playing, the graphs update whenever new data becomes known, whatever the step,
  except with the *Fast chart* switch turned off: then they move on one step at a time.
- **Speed** sets how fast belief time passes. At 1×, 6 hours pass per second.

Press ``p`` to play or pause, ``s`` to stop, ``n`` to move one step ahead, ``b`` to move one step back, ``r`` to rewind (play backward), and ``+`` or ``-`` to speed up or slow down.
The sensor page offers the same replay.

.. _view_asset_properties:

Properties page
---------------

The properties page allows you to view and edit the properties of the asset,
including attributes, sensors and child assets.
Also, it lists stored secret names and expiration times without exposing their values.

You can also delete the asset by clicking on the "Delete this asset" button.

.. image:: https://github.com/FlexMeasures/screenshots/raw/main/screenshot_asset_properties.png
    :align: center
..    :scale: 40%

|

Editing an asset's flex-model
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Per asset, you can set fields in :ref:`the flex-model <flex_models_and_schedulers>`. The flex model dialogue allows you to define a set or a single value type based on what the field allows, these include fixed values, sensors, floats, list (sensors or fixed values) and booleans. Initially, no fields are set.

.. image:: https://github.com/FlexMeasures/screenshots/raw/main/screenshot_asset_flexmodel.png
    :align: center
..    :scale: 40%

|

Flex context overview
"""""""""""""""""""""""

* **Left Panel:** Displays a list of currently configured fields.
* **Right Panel:** Shows details of the selected field and provides a form to modify its value.

Adding a field
"""""""""""""""
1.  **Select Field:** Choose the desired field from the dropdown menu in the top right corner of the modal.
2.  **Add Field:** Click the "Add Field" button next to the dropdown.
3.  The field will be added to the list in the left panel.

Setting a field value
"""""""""""""""""""""

1.  **Select Field (if it is not selected yet):** Click on the field in the left panel.
2.  **Save Value:** In the right panel, use the provided form to set the field's value.

    * Some fields may only accept a sensor value.
    * Other fields may accept either a sensor or a fixed value.

|

.. _view_asset_status:

Status page
-----------

For each asset, you can also visit a status page to see if your data connectivity and recent jobs are okay.

For data connectivity, all sensors on the asset's graph page and from its flex context are tracked.
Those can sit on a sub-asset or on another asset entirely, so the *Asset* column names the asset each sensor belongs to.

For jobs, those of the asset's sub-assets are listed as well, so that a site asset shows what happened anywhere below it, even when jobs are triggered on a child asset.
Here too, an *Asset* column names the asset each job happened on, which is what tells the levels apart.
Switch off "Include jobs of sub-assets" to list only the jobs of the asset itself, and we will remember that for the rest of your session.

Below is a fictious example, where the toy battery (from our tutorial) has schedules discharging data, but also some added by a user, and wind production data is part of the battery's flex context. There have been three succesful scheduling jobs.

.. image:: https://github.com/FlexMeasures/screenshots/raw/main/screenshot_status_page.png
    :align: center
..    :scale: 40%

|
   
Hovering over the traffic light will tell you how long ago this most recent entry is and why the light is red, yellow or green.

For jobs, you can also get more information (e.g. error message) by hovering over the traffic light.

You can also click the "Info" button, to see much information about how the scheduling or forecasting job
was configured. Here is an example:


.. image:: https://github.com/FlexMeasures/screenshots/raw/main/screenshot_status_page_job_info.png
    :align: center
..    :scale: 40%

|

.. _view_asset_auditlog:

Audit log 
----------

The audit log lets you see who made what changes to the asset over time. 
This is how the audit log looks for the history of actions taken on an asset:

.. image:: https://github.com/FlexMeasures/screenshots/raw/main/screenshot-auditlog.PNG
    :align: center
..    :scale: 40%

|

.. _view_asset_automations:

Automations page
----------------

The automations page lists the recurring tasks that compute forecasts, schedules or reports for the asset, one tab per kind.
By default, it includes the automations of the asset's sub-assets, and names the asset each automation belongs to.
From here, you can create a new automation, and view, run, edit, deactivate or delete an existing one.
See :ref:`automations` for how they work.

.. image:: https://github.com/FlexMeasures/screenshots/raw/main/screenshot_asset_automations.png
    :align: center
..    :scale: 40%

|

.. _view_asset_connectors:

Connectors page
---------------

The connectors page shows the connector which pairs the devices of the asset, such as an S2 Connect CEM.
The host of the server couples a connector to an asset with ``asset`` in :ref:`FLEXMEASURES_CONNECTORS <connectors-config>`.
If the host allows it (see :ref:`FLEXMEASURES_CONNECTOR_LINK_ORIGIN <connectors-config>`), you can also add a connector on this page yourself.
On an asset without a connector, the page leads to the connector of an asset higher up, or else says how to get one.

To add a connector, name it and press **Get installation code**.
Start the connector with that code and the address of the server, within 15 minutes; the page shows the code only once, and **New installation code** gives another one.
The connector then connects to FlexMeasures by itself, so your network needs no open port, and it works on behalf of your organisation as a user of its own (which counts as a user in your organisation's plan).
It checks in every few seconds, so it can take some seconds before it answers, such as when you ask for a pairing code.
The page shows what the connector reported at its last check-in, and says when that was.
**Remove connector** disconnects it for good, while the assets of its devices are kept.
When the host transfers the asset to another organisation, the connector moves along and keeps running.
If somebody else should run it from then on, press **New installation code** and install the connector with that code, which locks out the earlier installation.
This also resets the connector's user: its password, its email address, and any roles beyond those of an ordinary member.
If the connector could add devices without asking (see below), that is off again, too, until you turn it back on.

A connector may also find devices by itself, such as a charger which connects to it.
Such a device is listed under **Waiting for approval**, with what it says about itself, and FlexMeasures records nothing for it yet.
**Approve** adds an asset for it (with the name you give it) under this asset, or under an asset below it which you pick, after which the connector starts to record its data.
**Reject** keeps it from getting an asset; you can still approve it later.
With **Add devices without asking**, the devices which the connector announces from then on get an asset right away. That includes a device which waits already, once the connector announces it again, but not one which you rejected.
Devices which you pair with a code need no approval.
If you replace a connector, a device which had an asset before gets the same asset back when you approve it, once you removed the earlier connector.

With a connector, it shows the connector's health, its paired devices (and whether each is connected now) and the devices waiting to pair, as described under :ref:`admin_connectors`.
Everyone who may read the asset can look. Adding and removing connectors, and pairing and unpairing devices, take the role ``account-admin`` in the asset's organisation, or ``consultant`` for it.
The asset's audit log shows who added or removed a connector, asked for a pairing code, sent a code to a device, unpaired a device, or approved or rejected one.

|
