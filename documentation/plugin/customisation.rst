.. _plugin_customization:


Plugin Customization
=======================


Adding your own scheduling algorithm
-------------------------------------

FlexMeasures comes with in-built scheduling algorithms for often-used use cases. However, you can use your own algorithm, as well.

The idea is that you'd still use FlexMeasures' API to post flexibility states and trigger new schedules to be computed (see :ref:`posting_flex_states`),
but in the background your custom scheduling algorithm is being used.

Let's walk through an example!

First, we need to write a class (inhering from the Base Scheduler) with a ``schedule`` function which accepts arguments just like the in-built schedulers (their code is `here <https://github.com/FlexMeasures/flexmeasures/tree/main/flexmeasures/data/models/planning>`_).
The following minimal example gives you an idea of some meta information you can add for labeling your data, as well as the inputs and outputs of such a scheduling function:

.. code-block:: python

    from datetime import datetime, timedelta
    import pandas as pd
    from pandas.tseries.frequencies import to_offset
    from flexmeasures import Scheduler, Sensor


    class DummyScheduler(Scheduler):

        __author__ = "My Company"
        __version__ = "2"

        def compute(
            self,
            *args,
            **kwargs
        ):
            """
            Just a dummy scheduler that always plans to consume at maximum capacity.
            (Schedulers return positive values for consumption, and negative values for production)
            """
            return pd.Series(
                self.sensor.get_attribute("capacity_in_mw"),
                index=pd.date_range(self.start, self.end, freq=self.resolution, inclusive="left"),
            )
    
        def deserialize_config(self):
            """Do not care about any flex config sent in."""
            self.config_deserialized = True


.. note:: It's possible to add arguments that describe the asset flexibility model and the flexibility (EMS) context in more detail.
          For example, for storage assets we support various state-of-charge parameters. For details on flexibility model and context,
          see :ref:`describing_flexibility` and the `[POST] /sensors/(id)/schedules/trigger <../api/v3_0.html#post--api-v3_0-sensors-id-schedules-trigger>`_ endpoint.
        

Finally, make your scheduler be the one that FlexMeasures will use for certain sensors:


.. code-block:: python

    from flexmeasures import Sensor
    
    my_sensor = Sensor.query.filter(Sensor.name == "My power sensor on a flexible asset").one_or_none()
    my_sensor.attributes["custom-scheduler"] = "DummyScheduler"


From now on, all schedules (see :ref:`tut_forecasting_scheduling`) which are requested for this sensor should
get computed by your custom function! For later lookup, the data will be linked to a new data source with the name "My Opinion".


Adding your own forecasting algorithm
-------------------------------------

FlexMeasures comes with an in-built generic forecasting algorithm that should fit many use cases. However, you can use your own algorithm, as well, made available through your plugin.

Let's walk through an example, very similar to that for scheduling, but there are a few differences.

First, we need to write a class (inhering from the Base Forecaster) with a ``_compute_forecasts`` function which accepts arguments just like the in-built forecaster (its code is `here <https://github.com/FlexMeasures/flexmeasures/tree/main/flexmeasures/data/models/forecasting>`_).
The following minimal example gives you an idea of some meta information you can add for labeling your data, as well as the inputs and outputs of such a forecasting function:

.. code-block:: python

    from marshmallow import Schema
    from timely_beliefs import BeliefsDataFrame
    from flexmeasures import Forecaster, Sensor

    class DummyForecaster(Forecaster):

    __author__ = "My Company"
    __version__ = "1"

    _config_schema = Schema(unknown="include")
    _parameters_schema = Schema(unknown="include")

    def _compute_forecast(self, **kwargs):
        target_sensor: Sensor = kwargs["sensor"]
        bdf = BeliefsDataFrame()
        return [
            {
                "sensor": target_sensor,
                "data": bdf,
            },
        ]

To check that your forecaster is registered correctly:

.. code-block:: python

    flexmeasures show forecasters

To use the forecaster through the CLI:

.. code-block:: python

    flexmeasures add forecasts --forecaster DummyForecaster

.. note:: FlexMeasures saves the forecasts your forecaster returns, and says how many were new.
   There is no need to save them yourself;
   a forecaster that still does costs nothing extra, since beliefs already on record are not saved again.
   A forecaster that queues its own jobs, as the built-in ``TrainPredictPipeline`` does, saves what those jobs compute.

You can also build on the built-in ``TrainPredictPipeline``, rather than on ``Forecaster`` directly,
and one rule tells its methods apart: a ``compute`` method returns forecasts without recording anything,
while a ``run`` method records what it computes.
An override of ``compute_cycle`` therefore changes how a forecast is computed without taking on where it is kept,
which ``flexmeasures.data.services.forecasting`` sees to.
What each of these methods returns is described in its docstring.


.. _plugin_forecasting_models:

Adding your own forecasting model
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

If you only want another model than LightGBM, you can keep the built-in ``TrainPredictPipeline``, with its regressors, training periods and automations, and register your model from your plugin's ``__init__.py``:

.. code-block:: python

    from flexmeasures.data.models.forecasting.custom_models import register_model

    register_model("MyModel", "my_plugin.models:MyModel")

The model is named by its import path, so its dependencies are only imported when a forecast uses it.
A forecaster config then chooses it with ``{"model": "MyModel"}``. A config that names a model nobody registered is refused.

Your class inherits from ``flexmeasures.data.models.forecasting.custom_models.base_model.BaseModel``:

- ``_setup`` prepares the model. If you fill ``self.models`` with one Darts model per forecast horizon, the inherited ``fit`` and ``predict`` use them. Otherwise, override both; ``predict`` returns a Darts ``TimeSeries`` with the next ``self.max_forecast_horizon`` values, with samples if ``self.probabilistic`` is set.
- ``from_pipeline`` creates the model from the pipeline's arguments. By default, it passes the config's ``model-params`` to ``__init__`` as keyword arguments. Override it if your model needs anything else, such as the sensor's resolution.
- Set ``reads_missing_values = True`` if your model handles gaps itself. It then gets gaps in the history of the sensor being forecast as NaN, rather than interpolated.

.. note:: The API only accepts the ``model-params`` that tune LightGBM. Set those of your own model through the CLI, or give them defaults in your class.


Deploying your plugin via Docker
----------------------------------

You can extend the FlexMeasures Docker image with your plugin's logic.

Imagine your plugin package (with an ``__init__.py`` file, one of the setups we discussed in :ref:`plugin_showcase`) is called ``flexmeasures_testplugin``.
Then, this is a minimal possible Dockerfile ― containers based on this will serve FlexMeasures (see the original Dockerfile in the FlexMeasures repository) with the plugin logic, like endpoints:

.. code-block:: docker

    FROM lfenergy/flexmeasures

    COPY flexmeasures_testplugin/ /app/flexmeasures_testplugin
    ENV FLEXMEASURES_PLUGINS="/app/flexmeasures_testplugin"

You can of course also add multiple plugins this way.

If you also want to install your requirements, you could for instance add these layers:

.. code-block:: docker

    COPY requirements.txt /app/requirements.txt
    RUN pip install --no-cache-dir -r /app/requirements.txt

.. note:: No need to install flexmeasures here, as the Docker image we are based on already installed FlexMeasures from code. The FlexMeasures image has a virtual environment at ``/app/.venv`` which is already in the PATH. Using ``pip install`` will add your plugin dependencies to this virtual environment.


Adding your own style sheets
----------------------------

You can style your plugin's pages in a distinct way by adding your own style-sheet. This happens by overwriting FlexMeasures ``styles`` block. Add to your plugin's base template (see above):

.. code-block:: html 

    {% block styles %}
        {{ super() }}
        <!-- Our client styles -->
        <link rel="stylesheet" href="{{ url_for('our_client_bp.static', filename='css/style.css')}}">
    {% endblock %}

This will find `css/styles.css` if you add that folder and file to your Blueprint's static folder.

.. note:: This styling will only apply to the pages defined in your plugin (to pages based on your own base template). To apply a styling to all other pages which are served by FlexMeasures, consider using the config setting :ref:`extra-css-config`. 


Adding your own config settings
--------------------------------

FlexMeasures can automatically check for you if any custom config settings, which your plugin is using, are present.
This can be very useful in maintaining installations of FlexMeasures with plugins.
Config settings can be registered by setting the (optional) ``__settings__`` attribute on your plugin module:

.. code-block:: python

    __settings__ = {
        "MY_PLUGIN_URL": {
            "description": "URL used by my plugin for x.",
            "level": "error",
        },
        "MY_PLUGIN_TOKEN": {
            "description": "Token used by my plugin for y.",
            "level": "warning",
            "message_if_missing": "Without this token, my plugin will not do y.",
            "parse_as": str,
        },
        "MY_PLUGIN_COLOR": {
            "description": "Color used to override the default plugin color.",
            "level": "info",
            "default": "blue",
        },
    }

Alternatively, use ``from my_plugin import __settings__`` in your plugin module, and create ``__settings__.py`` with:

.. code-block:: python

    MY_PLUGIN_URL = {
        "description": "URL used by my plugin for x.",
        "level": "error",
    }
    MY_PLUGIN_TOKEN = {
        "description": "Token used by my plugin for y.",
        "level": "warning",
        "message_if_missing": "Without this token, my plugin will not do y.",
        "parse_as": str,
    }
    MY_PLUGIN_COLOR = {
        "description": "Color used to override the default plugin color.",
        "level": "info",
        "default": "blue",
    }


Each setting is described with the following (all optional) keys:

- ``description``: what the setting is used for. It is included in the log message when the setting is missing.
- ``level``: the level to log at when the setting is missing (``error`` by default).
- ``message_if_missing``: extra advice to log when the setting is missing, for instance where to get a token.
- ``parse_as``: the type the setting should have. FlexMeasures logs a warning if it has another type,
  and uses this type to interpret the setting when it is read from an environment variable (see below).
- ``default``: the value to fall back to when the setting is missing.
  FlexMeasures says in its log message whether a missing setting falls back to a default or stays unset,
  so declare a ``default`` here rather than only promising one in ``message_if_missing``.

Where these settings can be set
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Plugin settings are set just like FlexMeasures' own settings (see :ref:`configuration`):
in your FlexMeasures config file, or as environment variables.

Your plugin is registered after the config file has been read, so a setting that the config file sets keeps that value,
and the environment is only consulted for settings that are still unset.

Environment variables are strings, so declare a ``parse_as`` for any setting that should not be one.
FlexMeasures then reads ``parse_as: int`` and ``parse_as: float`` settings as numbers,
``parse_as: bool`` settings as ``True`` for ``1``, ``true``, ``yes`` or ``on`` (case-insensitively) and ``False`` otherwise,
and ``parse_as: list`` and ``parse_as: dict`` settings as JSON.

.. note:: While the test suite and the documentation build are running, FlexMeasures runs on defaults:
          it reads neither your config file nor the environment, so your plugin's settings are not read from the environment either.
          (A few of FlexMeasures' own settings are exceptions, among them ``FLEXMEASURES_ENV``, ``SECRET_KEY`` and ``SQLALCHEMY_TEST_DATABASE_URI``.)
          If your plugin has its own test suite, set your plugin's settings on the app config directly.


Set config programmatically - Example of using a custom logo
-------------------------------------------------------------

Finally, you might want to override some FlexMeasures configuration settings from within your plugin.
Some examples for possible settings are named on this page, e.g. the custom style (see above) or custom logo (see below).
There is a ``record_once`` function on Blueprints which can help with this. An example:

.. code-block:: python

    @our_client_bp.record_once
    def record_logo_path(setup_state):
        setup_state.app.config[
            "FLEXMEASURES_MENU_LOGO_PATH"
        ] = "/path/to/my/logo.svg"
    


Using a custom favicon icon
----------------------------

The favicon might be an important part of your customisation. You probably want your logo to be used.

First, your blueprint needs to know about a folder with static content (this is fairly common ― it's also where you'd put your own CSS or JavaScript files):

.. code-block:: python

    our_client_bp = Blueprint(
        "our_client",
        "our_client",
        static_folder="our_client/ui/static",
    )

Put your icon file in that folder. The exact path may depend on how you set your plugin directories up, but this is how a blueprint living in its own directory could work.

Then, overwrite the ``/favicon.ico`` route which FlexMeasures uses to get the favicon from:

.. code-block:: python

    from flask import send_from_directory
    from flexmeasures.ui import flexmeasures_ui

    @flexmeasures_ui.route("/favicon.ico")
    def favicon():
        return send_from_directory(
            our_client_bp.static_folder,
            "img/favicon.png",
            mimetype="image/png",
        )

Here we assume your favicon is a PNG file. You can also use a classic `.ico` file, then your mime type probably works best as ``image/x-icon``.


Customizing the breadcrumbs
---------------------------------

On asset and sensor pages, we show breadcrumbs on top (e.g. Account -> Asset -> ChildAsset -> Sensor).
Say you want to adapt this, so that some asset has a unique breadcrumb path.

Add an attribute to an asset or sensor named "breadcrumb_ancestry", e.g.:

.. code-block:: python

    my_asset.attributes["breadcrumb_ancestry"] = 
        [
            {"url": my_url, "name": "Top-level", "type": "Asset"},
            {"url": another_url, "name": "2nd-level", "type": "Asset"}
        ]

Then the page will show these two breadcrumbs.

.. note:: For child assets without their own custom attribute, their breadcrumbs will also have these breadcrumbs on the left, but they will add their own breadcrumbs as usual.


In the same way, you can customize the siblings that are shown as drop-down for the current (right-most) breadcrumb.
For this, the attribute is named "breadcrumb_siblings" and follows the same syntax. One use case might be to set it to empty (``[]``).


.. _attribute_namespaces:

Keeping your attributes under a namespace of their own
---------------------------------------------------------

A plugin or connector that stores its own details on assets or sensors, such as a device's identifier in another system, best keeps them under one attribute named after it.
That keeps them apart from attributes that FlexMeasures, users and other plugins set, and makes it clear who wrote them.
For example, a connector speaking S2 could keep a device's details like this:

.. code-block:: python

    my_asset.attributes["s2"] = {
        "node-id": "e3b0c442",
        "manufacturer": "Acme",
        "power-ranges": [["0 kW", "0 kW"], ["0.8 kW", "2.5 kW"]],
    }

A plugin lists the namespaces it writes on its module, and FlexMeasures adds them to the :ref:`FLEXMEASURES_ATTRIBUTE_NAMESPACES <attribute-namespaces-config>` setting when it loads the plugin:

.. code-block:: python

    __attribute_namespaces__ = ["my_plugin"]

A connector that writes through the API from outside FlexMeasures cannot do that, so the host lists its namespace in that setting itself.
The namespaces of connectors for the device protocols ``s2``, ``ocpp``, ``matter``, ``eebus`` and ``modbus`` are listed there by default.
On the asset, sensor and organisation pages, the UI shows each listed namespace as a table of its own, headed by its name.
The other attributes share one table, where a mapping that is not a listed namespace (such as ``status_specs``) is shown as one row of JSON.

.. note:: Secrets, such as a provider's tokens, do not belong in attributes. See :ref:`storing_connection_secrets`.


Creating your own template assets (for scaling setups)
-----------------------------------------------------------

In FlexMeasures, you can create new assets by copying existing ones. This can be great for repeating a successful setup,
e.g. as you are servicing the same kind of site often.

- You can manually set up a well-working asset, with flex-config, sensors, child assets etc and then copy it in the UI.
- You can also copy it via the API endpoint for asset copying, and make that part of your workflow.
- Finally, you could script the template. Your plugin can make sure on startup that custom template assets exist, programmatically. For FlexMeasures' own initial templates, which are scripted on startups, you might find the code in ``flexmeasures/data/scripts/data_gen.py::_ensure_public_root_asset()`` useful.


Validating arguments in your CLI commands with marshmallow
-----------------------------------------------------------

Arguments to CLI commands can be validated using `marshmallow <https://marshmallow.readthedocs.io/>`_.
FlexMeasures is using this functionality (via the ``MarshmallowClickMixin`` class) and also defines some custom field schemas.
We demonstrate this here, and also show how you can add your own custom field schema:

.. code-block:: python

    from datetime import datetime

    import click
    from flexmeasures.data.schemas import AwareDateTimeField
    from flexmeasures.data.schemas.utils import MarshmallowClickMixin
    from marshmallow import fields

    class CLIStrField(fields.Str, MarshmallowClickMixin):
        """
        String field validator, made usable for CLI functions.
        You could also define your own validations here.
        """

    @click.command("meet")
    @click.option(
        "--where",
        required=True,
        type=CLIStrField(),
        help="(Required) Where we meet",
    )
    @click.option(
        "--when",
        required=False,
        type=AwareDateTimeField(format="iso"),  # FlexMeasures already made this field suitable for CLI functions
        help="[Optional] When we meet (expects timezone-aware ISO 8601 datetime format)",
    )
    def schedule_meeting(
        where: str,
        when: datetime | None = None,
    ):
        print(f"Okay, see you {where} on {when}.")


Customising the login page teaser
----------------------------------

FlexMeasures shows an image carousel next to its login form (see ``ui/templates/admin/login_user.html``).

You can overwrite this content by adding your own login template and defining the ``teaser`` block yourself, e.g.:

.. code-block:: html

    {% extends "admin/login_user.html" %}

    {% block teaser %}

        <h1>Welcome to my plugin!</h1>

    {% endblock %}

Place this template file in the template folder of your plugin blueprint (see above). Your template must have a different filename than "login_user", so FlexMeasures will find it properly!

Finally, add this config setting to your FlexMeasures config file (using the template filename you chose, obviously):

 .. code-block:: python

    SECURITY_LOGIN_USER_TEMPLATE = "my_user_login.html"


.. _plugin_automation_types:

Adding your own automation type
--------------------------------

A custom automation type combines a :class:`~flexmeasures.data.models.data_sources.DataGenerator` with an automation handler.
The generator declares its inputs, outputs and strict configuration and parameter schemas.
The handler gives the type a stable identifier, display name and worker queue.

Let's walk through an example!
This small plugin adds an ingestion automation type (it is the one FlexMeasures' own tests use):

.. literalinclude:: ../../flexmeasures/data/tests/plugins/mock_ingestion/__init__.py
    :language: python

A few things to note:

- FlexMeasures only registers plugins with a Flask Blueprint, so an automation-only plugin still declares one.
- ``input_sensors`` and ``output_sensors`` must list every sensor the generator reads or writes.
  The worker refuses results for any other sensor.
- ``_compute`` receives the parameters as keyword arguments, and returns a list of dictionaries with ``sensor`` and ``data`` (a ``BeliefsDataFrame``) keys.
  A real ingestion plugin would fetch its data from an external service here.
- Unknown top-level fields in the configuration or parameters are always refused.
- The handler's ``queue`` must be one of ``forecasting``, ``scheduling``, ``ingestion`` or ``reporting``.
- ``safe_to_retry=True`` declares that a job of this type can be run again after it failed, also when it failed halfway,
  which lets its automations set ``max-job-retries`` (see :ref:`automation_retry_settings`).
  A job that lost its worker or a connection is then retried even if its automation sets no retries.
  Leave it out (it is off by default) for a generator that does more than return results, such as one that sends a command to a device,
  as running it again could send that command twice.
- ``safe_to_requeue=True`` declares that a run of this type can be queued again after queueing it failed,
  which lets its automations set ``max-dispatch-attempts`` and ``dispatch-retry-delay`` (see :ref:`automation_retry_settings`).
  A handler that leaves queueing to FlexMeasures, as this one does, can declare that, as each run's job gets an ID derived from the run, so a second attempt queues it only if the first one did not.
  Leave it out (it is off by default) for a handler that overrides ``run`` to queue its jobs in a way of its own, as a second attempt could queue the same work twice.

The generator's results are recorded under a data source, whose type is ``__data_generator_base__`` and whose version is the generator class's ``__version__``.
The version is stored when the automation is created, and runs only go ahead while the installed generator has that same version.
So raising that ``__version__`` means existing automations need to be recreated (the module's ``__version__`` is the plugin's own version, and does not affect them).

The data source belongs to the organisation that owns the automation's asset.
On a public asset it belongs to no organisation, unless the sensors written to belong to one.
A plugin that imports data of an outside party, such as a market or weather service, can name that party's organisation for this case,
so that the ``source-account`` filter (see :ref:`sources`) finds the imported data.
To do so, overwrite ``get_provider_account`` in the generator:

.. code-block:: python

    def get_provider_account(self):
        return db.session.scalar(select(Account).filter_by(name="My weather service"))

The hook takes no arguments.
Decide from what the generator itself knows: its class and its configuration, ``self._config``, validated against its schema.
It is not handed the sensors or assets written to — if your decision needs those, overwrite ``derive_source_account(output_sensors)`` or the ``source_account`` property instead.
FlexMeasures calls the hook only when no organisation owns any of the assets written to.

FlexMeasures calls it when it looks up or creates a data source, so existing data sources keep the organisation they have.
The organisation is part of what identifies a data source.
So once the plugin names one, a new automation, or an existing one given a new configuration, no longer finds the data source it made before without an organisation, and gets a new one.
To prevent that, set the organisation on the existing data source.

Make sure the plugin is listed in ``FLEXMEASURES_PLUGINS`` (see :ref:`plugin-config`) for the web app, the automation dispatcher and the worker alike,
and run a worker for the handler's queue (here ``flexmeasures jobs run-worker --queue ingestion``).

Now you can create an automation with configuration and parameter files, for instance ``ingestion-config.yml``:

.. code-block:: yaml

    sensor: 12

and ``ingestion-parameters.yml``:

.. code-block:: yaml

    value: 17.5

The sensor must belong to the automation's asset or one of its descendants.

Create the automation inactive, so you can try it out first:

.. code-block:: bash

    flexmeasures add automation --asset 3 --name "Import site measurements" \
        --type mock-ingestion --cron "*/15 * * * *" --timezone Europe/Amsterdam \
        --config ingestion-config.yml --parameters ingestion-parameters.yml --inactive

Use ``flexmeasures jobs run-automation --automation ID`` to verify one run locally before activating its recurrence.
See :ref:`automations` for more about this command.

Type identifiers must be unique across built-in types and installed plugins.
The built-in identifiers ``forecasting``, ``scheduling`` and ``reporting`` are reserved.
Keep identifiers stable: stored automations refer to them, so removing or renaming a handler makes those automations unavailable until the plugin is restored or the automations are migrated.
Do not store credentials in generator configuration or automation parameters; read credentials from deployment settings instead.

For app extensions that do not use plugin discovery, register a handler during app initialization with ``register_automation_handler(app, handler)`` from ``flexmeasures.data.automations``.
Registration belongs to each Flask application, allowing separate applications to load different handlers.


Adding your own chart types
---------------------------

An asset's graphs can be drawn as different chart types, which the asset page offers in a picker, and which the chart API takes as ``chart-type``.
A plugin can add its own chart type by registering it when the plugin is set up, for instance in its ``__init__.py``:

.. code-block:: python

    from flexmeasures.data.models.charts.chart_types import AssetChartType, register_asset_chart_type


    def heat_pumps_layout(sensors_to_show: list[dict]) -> list[dict]:
        """The graphs to draw (and whose sensor data to load), from the asset's validated sensors_to_show."""
        return [graph for graph in sensors_to_show if graph.get("title") == "Heat pumps"]


    def chart_for_heat_pumps(sensors_to_show: list[dict], **kwargs) -> dict:
        """Return the Vega-Lite specs of the chart."""
        ...


    register_asset_chart_type(
        AssetChartType(
            name="my-plugin-heat-pumps",
            label="Heat pumps",
            description="the heat pumps of the site",
            applies_to=lambda asset: asset.generic_asset_type.name == "heat-pump-site",
            layout=heat_pumps_layout,
            builder=chart_for_heat_pumps,
        )
    )

Prefix the name with your plugin's name, so it does not clash with chart types FlexMeasures may add later; a name that is already taken is refused.

The layout must hold every sensor the builder draws: the chart's data (``chart_data``) is loaded for the layout's sensors only, so a graph the builder draws outside the layout comes up empty.

A sensor's data can likewise be drawn as different chart types, which the sensor page offers in a picker, and which the sensor chart endpoint (``/api/ui/sensor/<id>/chart``) takes as ``chart-type``.
The built-in ones are ``bar-chart``, ``histogram``, ``daily-heatmap`` and ``weekly-heatmap``.
A plugin registers its own sensor chart type in the same way:

.. code-block:: python

    from flexmeasures.data.models.charts.chart_types import SensorChartType, register_sensor_chart_type


    def duration_curve(sensor, event_starts_after=None, event_ends_before=None, **kwargs) -> dict:
        """Return the Vega-Lite specs of the chart."""
        ...


    register_sensor_chart_type(
        SensorChartType(
            name="my-plugin-duration-curve",
            label="Duration curve",
            description="the sensor's values, sorted from high to low",
            applies_to=lambda sensor: sensor.unit in ("kW", "MW"),
            builder=duration_curve,
        )
    )

The sensor page offers it on the sensors it applies to.
The fast chart (the "Fast chart" toggle) only draws the built-in chart types, so the asset and sensor pages draw your chart types with Vega-Lite.

.. note:: The fields of ``AssetChartType`` and ``SensorChartType`` are provisional, and may still change before plugins can rely on them.


Letting admins manage your connector from the UI
-------------------------------------------------

The :ref:`connectors page <admin_connectors>` manages a connector daemon through a small HTTP admin API which the daemon exposes,
and which a host lists in :ref:`FLEXMEASURES_CONNECTORS <connectors-config>`.
FlexMeasures calls it server-side with ``flexmeasures.utils.connector_admin.ConnectorAdminClient``, sending ``Authorization: Bearer <token>``.
A daemon which answers these routes shows up on the page without any further code in FlexMeasures:

* ``GET /health`` answers ``200`` with ``status`` (``"ok"`` or ``"degraded"``, with a ``detail``), ``connector`` (its kind, such as ``"s2connect"``), ``version``, ``started-at``,
  ``endpoint-name``, ``node-id``, ``fingerprint`` (``SHA256:...``), ``pairing-url``, ``deployment``, ``devices-paired`` and ``devices-connected``.
* ``GET /devices`` answers a list of ``{"node-id", "name", "asset-id", "paired-at", "connected", "last-seen", "control-type", "address"}``, where ``asset-id`` is the FlexMeasures asset the device maps to (``null`` until its first connection).
* ``POST /pairing-code`` (empty body) answers ``201`` with ``code``, ``expires-at``, ``ttl`` (seconds), ``fingerprint``, ``pairing-url`` and ``qr-svg`` (an SVG document, or ``null``),
  or ``429 {"error": "rate_limited", "retry-after": 5}`` when codes are requested faster than once per 5 seconds.
* ``DELETE /devices/{node-id}`` answers ``204`` once the device is unpaired (its FlexMeasures asset is kept), or ``404 {"error": "not_found"}``.
* ``GET /pairing-attempts`` (optional, FlexMeasures tolerates a ``404``) answers a list of ``{"at", "address", "outcome", "detail"}``, with ``outcome`` one of ``paired``, ``rejected`` or ``expired``.
* ``GET /pairing-candidates`` (optional: on a ``404`` the page leaves out its *Waiting to pair* section) answers a list of the devices which wait to be paired,
  ``{"node-id", "kind", "name", "brand", "model", "address", "prepared", "error"}``, where ``kind`` is ``"longpolling"`` for a device which waits for a code to be typed in,
  or ``"prepare"`` for a device which asked the daemon for a code (S2 Connect ``preparePairing``), which the daemon then also lists as ``pairing-code`` (to be accepted on the device).
* ``POST /pairing-candidates/{node-id}/pair`` with ``{"pairing-code": "..."}``, the code the device shows, answers ``202`` once the daemon starts pairing,
  ``400 {"error": "invalid_pairing_code"}`` when it refuses the code, or ``404 {"error": "not_found"}`` when the device no longer waits.
* ``POST /pairing-candidates/{node-id}/prepare`` (empty body) asks the device, on its next poll, to show its own pairing code (S2 Connect ``preparePairing``), for the admin to type in with ``pair``,
  and ``DELETE /pairing-candidates/{node-id}/prepare`` withdraws a request for a code (S2 Connect ``cancelPreparePairing``), also the code offered to a device of kind ``"prepare"``;
  both answer ``202`` (the ``DELETE`` also ``204``), or ``404 {"error": "not_found"}`` when the device no longer waits.

Timestamps are RFC 3339 with an offset. A wrong or missing token answers ``401 {"error": "unauthorized"}``;
a daemon without a token configured should serve loopback peers only and answer ``403`` to others.
The page shows the QR code SVG as an image (a ``data:`` URI in an ``<img>``), so it runs no scripts and loads no other resources;
keep it a self-contained SVG document of at most 64 kB, with the SVG namespace (``xmlns="http://www.w3.org/2000/svg"``), without which browsers do not draw an SVG as an image.
