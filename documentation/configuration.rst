.. _configuration:

Configuration
=============

The following configurations are used by FlexMeasures.

Required settings (e.g. postgres db) are marked with a double star (**).
To enable easier quickstart tutorials, continuous integration use cases and basic usage of FlexMeasures within other projects, these required settings, as well as a few others, can be set by environment variables ― this is also noted per setting.
Recommended settings (e.g. mail, redis) are marked by one star (*).

.. note:: FlexMeasures is best configured via a config file. The config file for FlexMeasures can be placed in one of two locations: 


* in the user's home directory (e.g. ``~/.flexmeasures.cfg`` on Unix). In this case, note the dot at the beginning of the filename!
* in the app's instance directory (e.g. ``/path/to/your/flexmeasures/code/instance/flexmeasures.cfg``\ ). The path to that instance directory is shown to you by running flexmeasures (e.g. ``flexmeasures run``\ ) with required settings missing or otherwise by running ``flexmeasures shell``. Under :ref:`docker_configuration`, we explain how to load a config file into a FlexMeasures Docker container.


Basic functionality
-------------------

LOGGING_LEVEL
^^^^^^^^^^^^^

Level above which log messages are added to the log file. See the ``logging`` package in the Python standard library.

Default: ``logging.WARNING``

.. note:: This setting is also recognized as environment variable.


.. _modes-config:

FLEXMEASURES_MODE
^^^^^^^^^^^^^^^^^

The mode in which FlexMeasures is being run, e.g. "demo" or "play".
This is used to turn on certain extra behaviours, see :ref:`modes-dev` for details.

Default: ``""``


FLEXMEASURES_HOSTS_AND_AUTH_START
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Configuration used for entity addressing. This contains the domain on which FlexMeasures runs
and the first month when the domain was under the current owner's administration.

Default: ``{"flexmeasures.io": "2021-01"}``


.. _plugin-config:

FLEXMEASURES_PLUGINS
^^^^^^^^^^^^^^^^^^^^^^^^^

A list of plugins you want FlexMeasures to load (e.g. for custom views or CLI functions). 
This can be a Python list (e.g. ``["plugin1", "plugin2"]``) or a comma-separated string (e.g. ``"plugin1, plugin2"``).

Two types of entries are possible here:

* File paths (absolute or relative) to plugins. Each such path needs to point to a folder, which should contain an ``__init__.py`` file where the Blueprint is defined.
* Names of installed Python modules.

An entry that is not spelled out as a path (i.e. a bare name like ``my_plugin``) is imported the way Python imports any module, i.e. resolved along ``sys.path``, rather than loaded from the folder of that name in the working directory ― which is easily the case when you start FlexMeasures from your plugin's own repository.
So an installed plugin is used even when such a folder is present, unless the working directory itself comes first on ``sys.path``, in which case normal import resolution applies and that copy is imported (as a module, not a second time by path).
To load a folder on purpose, spell out its path, e.g. ``./my_plugin``.

Added functionality in plugins needs to be based on Flask Blueprints. See :ref:`plugins` for more information and examples.

Default: ``[]``

.. note:: This setting is also recognized as environment variable (since v0.14, which is also the version required to pass this setting as a string).

.. _connectors-config:

Connectors
----------

FLEXMEASURES_CONNECTORS
^^^^^^^^^^^^^^^^^^^^^^^

The connector daemons this server manages from its :ref:`connectors page <admin_connectors>`, as a list of dicts.
A connector daemon, such as an S2 Connect CEM, runs as its own process next to FlexMeasures, pairs devices over its protocol,
and exposes a small admin API through which FlexMeasures reads its health and devices, hands out pairing codes and unpairs devices.

.. code-block:: python

    FLEXMEASURES_CONNECTORS = [
        {"name": "S2 Connect lab", "admin_url": "https://cem.local:8443/admin", "token": "...", "tls_fingerprint": "SHA256:3F:A1:...:9C"},
    ]

* ``name``: the display name, which also gives the connector its URL slug (lowercase, with dashes); names must be unique.
* ``admin_url``: the base URL of the daemon's admin API. It must use ``https``, or ``http`` on the loopback interface only, because the admin token travels with every request.
* ``token``: the daemon's admin token (optional, for a daemon on the loopback interface which does not require one).
* ``tls_fingerprint``: the SHA-256 fingerprint of the daemon's certificate (optional), as the daemon shows it on its connector page or in its logs (``SHA256:AB:CD:...``), or as plain hex.
  FlexMeasures then trusts that one certificate and no other, which is the way to talk to a daemon with a self-signed certificate.
  When the daemon gets a new certificate, update the fingerprint here.
* ``ca_bundle``: the path of a PEM file (or a directory of them) with the CA certificates to verify the daemon's certificate against, instead of the system's (optional),
  for a daemon whose certificate an in-house CA signed. Set either ``tls_fingerprint`` or ``ca_bundle``, not both; each needs an ``https`` ``admin_url``.
* ``verify_tls``: whether to verify the daemon's TLS certificate (optional, default ``True``).
  Setting it to ``False`` lets anyone between FlexMeasures and the daemon read the admin token, so FlexMeasures logs a warning at startup; pin the certificate with ``tls_fingerprint`` instead.
* ``allow_http``: whether to accept a plain ``http`` ``admin_url`` on an address other than the loopback interface (optional, default ``False``).
  Set it to ``True`` only for a daemon on a network you trust, as the admin token then travels unencrypted. FlexMeasures logs a warning at startup for each connector which uses it.
* ``asset``: the ID of the asset whose devices the connector pairs (optional), such as a building.
  The connector then also shows on the :ref:`Connectors page of that asset <view_asset_connectors>`,
  where the admins of the asset's organisation can pair and unpair devices themselves.
  This does not tell the daemon where to create the assets of new devices, so configure the daemon for the same asset.
  Leave it out for a connector which several organisations share, as that page shows all of the connector's devices.

The setting is checked when FlexMeasures starts, which refuses to run on an entry with a problem rather than discovering it on the page.
FlexMeasures calls the admin API server-side, so the token never reaches a browser.

Default: ``[]``


FLEXMEASURES_CONNECTOR_LINK_ORIGIN
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The origin at which connectors reach this server to pair with it, such as ``"https://flexmeasures.example.com"``.
Setting it lets the admins of an organisation add connectors themselves, on the :ref:`Connectors page of an asset <view_asset_connectors>`
(as a host can with ``flexmeasures add connector``).
Such a connector needs no entry in ``FLEXMEASURES_CONNECTORS``: it pairs with FlexMeasures by a one-time installation code and then checks in every few seconds (see below), rather than being called at an admin URL.
So it needs no open port, and FlexMeasures needs no WebSockets or long-lived connections.

Put the origin at which connectors reach this server: scheme and host, plus the port if it is not the scheme's default, without a path.
It goes into the proofs both sides exchange while pairing, so a connector which was led to another address (a relay) cannot pair;
for the same reason it comes from this setting, and never from a request's ``Host`` header.

Default: ``None`` (connectors cannot be added in the UI, nor pair with this server)


FLEXMEASURES_CONNECTOR_CHECK_IN_INTERVAL
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

How often a connector which an organisation added itself checks in with FlexMeasures.
With each check-in, the connector reports its health and devices, and picks up what somebody asked of it on its page, such as a pairing code.
So this is about how long such an action may have to wait for the connector, and how old the devices on the page may be.
FlexMeasures asks a connector to check in every second for a minute after somebody who may manage it opens its page, so then an action usually takes a second or two.

A shorter interval means more requests, which count towards the API's rate limit per IP address (see :ref:`rate-limiting-config`).
A longer one means that an action keeps a web server thread waiting for longer: until the connector answers, and at most for this interval plus 10 seconds.
Keep that below the timeouts of your web server and of any proxy in front of it.
For example, gunicorn by default stops a worker which has a single thread after 30 seconds, and nginx gives up on a request after 60 seconds.
A connector counts as not connected once it missed a few check-ins (three, or half a minute if that is longer).

Default: ``timedelta(seconds=10)``


FLEXMEASURES_CONNECTOR_ACCESS_TOKEN_MAX_IDLE
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

How long the access token of a connector which checks in lasts unused.
Each check-in restarts this period.
A connector which stays offline for longer has to pair again, with a new installation code.

Default: ``timedelta(days=7)``


UI
--

.. _mapbox_access_token:

MAPBOX_ACCESS_TOKEN
^^^^^^^^^^^^^^^^^^^

Token for accessing the MapBox API (for displaying maps on the dashboard and asset pages). You can learn how to obtain one `here <https://docs.mapbox.com/help/glossary/access-token/>`_

Default: ``None``

.. note:: This setting is also recognized as environment variable.


.. _bounding_box_config:

FLEXMEASURES_DEFAULT_BOUNDING_BOX
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The default bounding box of maps if the user has no geolocated assets yet.

Default: ``(54, 2), (50.732, 7.808)`` (`The Netherlands after the oceans drop 50 meters <https://what-if.xkcd.com/53/>`_)


FLEXMEASURES_PLATFORM_NAME
^^^^^^^^^^^^^^^^^^^^^^^^^^

Name being used in headings and in the menu bar.

For more fine-grained control, this can also be a list, where it's possible to set the platform name for certain account roles (as a tuple of view name and list of applicable account roles). In this case, the list is searched from left to right, and the first fitting name is used.

For example, ``("MyMDCApp", ["MDC"]), "MyApp"]`` would show the name "MyMDCApp" for users connected to accounts with the account role "MDC", while all others would see the name "/MyApp".

.. note:: This fine-grained control requires FlexMeasures version 0.6.0

Default: ``"FlexMeasures"``


FLEXMEASURES_MENU_LOGO_PATH
^^^^^^^^^^^^^^^^^^^^^^^^^^^^

A URL path to identify an image being used as logo in the upper left corner (replacing some generic text made from platform name and the page title).
The path can be a complete URL or a relative from the app root. 

Default: ``""``


FLEXMEASURES_SUPPORT_PAGE
^^^^^^^^^^^^^^^^^^^^^^^^^^^^

A URL where users can ask the FlexMeasures host for technical support.
Will be displayed in the UI footer and on top of the OpenAPI docs page.
A path on the same site (such as ``/support``, from a plugin) is told which page the user came from (the referrer); an external URL is not.

Default: ``None``


FLEXMEASURES_SIGNUP_PAGE
^^^^^^^^^^^^^^^^^^^^^^^^^^^^

A URL where users can create an account (or ask the FlexMeasures host for one).
Will be displayed in the UI footer and on top of the OpenAPI docs page.

Default: ``None``


FLEXMEASURES_TOS_PAGE
^^^^^^^^^^^^^^^^^^^^^^^^^^^^

A URL where users can see the terms of service (TOS) under which FlexMeasures is being hosted.
Will be displayed in the UI footer and on top of the OpenAPI docs page.

Default: ``None``




.. _extra-css-config:

FLEXMEASURES_EXTRA_CSS_PATH
^^^^^^^^^^^^^^^^^^^^^^^^^^^^

A URL path to identify a CSS style-sheet to be added to the base template.
The path can be a complete URL or a relative from the app root. 

.. note:: You can also add extra styles for plugins with the usual Blueprint method. That is more elegant but only applies to the Blueprint's views.

.. note:: Users can switch the UI to a dark theme. To have your styles follow along, use the CSS variables of the UI (such as ``--fm-surface``, ``--fm-text`` and ``--primary-text-color``) instead of fixed colours, or add rules under ``[data-bs-theme="dark"]``.

Default: ``""``


FLEXMEASURES_JSONEDITOR_THEME
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Visual theme for the in-app JSON attributes editor (used on the sensor, asset and account pages).
The editor is rendered by `@json-editor/json-editor <https://github.com/json-editor/json-editor>`_
and the theme value is passed directly to that library.

Available values:

.. list-table::
   :header-rows: 1

   * - Value
     - Appearance
   * - ``"spectre"``
     - Spectre CSS styling.
   * - ``"bootstrap5"``
     - Bootstrap 5 styling.
   * - ``"barebones"``
     - Minimal unstyled HTML.
   * - ``"html"``
     - Plain HTML elements only, no extra classes.

Default: ``"spectre"``


.. _attribute-namespaces-config:

FLEXMEASURES_ATTRIBUTE_NAMESPACES
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The attribute keys under which connectors (and plugins) keep their own details, such as ``["s2"]`` for a connector that keeps its details under ``s2``.
On the asset, sensor and organisation pages, an attribute whose key is listed here and whose value is a mapping is shown as a table of its own, headed by its key.
Every other attribute shares the first table, and one whose value is a mapping (such as ``status_specs``) is shown there as one row of JSON.
By default, it lists the namespaces of connectors for the device protocols ``s2``, ``ocpp``, ``matter``, ``eebus`` and ``modbus``,
as such connectors write through the API from outside FlexMeasures, and are named after the protocol they speak.
List the namespaces that the other connectors you run write; a plugin adds its own (see :ref:`attribute_namespaces`), so it need not be listed here.
To show every attribute in one table, set it to ``[]``.

Default: ``["s2", "ocpp", "matter", "eebus", "modbus"]``


FLEXMEASURES_ROOT_VIEW
^^^^^^^^^^^^^^^^^^^^^^^^^^

Root view (reachable at "/"). For example ``"/dashboard"``.

For more fine-grained control, this can also be a list, where it's possible to set the root view for certain account roles (as a tuple of view name and list of applicable account roles). In this case, the list is searched from left to right, and the first fitting view is shown.

For example, ``[("metering-dashboard", ["MDC", "Prosumer"]), "default-dashboard"]`` would route to "/metering-dashboard" for users connected to accounts with account roles "MDC" or "Prosumer", while all others would be routed to "/default-dashboard".

If this setting is empty or not applicable for the current user, the "/" view will be shown (FlexMeasures' default dashboard or a plugin view which was registered at "/").

Default ``[]``

.. note:: This setting was introduced in FlexMeasures version 0.6.0


.. _menu-config:

FLEXMEASURES_MENU_LISTED_VIEWS
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

A list of the view names which are listed in the menu.

.. note:: This setting only lists the names of views, rather than making sure the views exist.

For more fine-grained control, the entries can also be tuples of view names and list of applicable account roles. For example, the entry ``("details": ["MDC", "Prosumer"])`` would add the "/details" link to the menu only for users who are connected to accounts with roles "MDC" or "Prosumer". For clarity: the title of the menu item would read "Details", see also the FLEXMEASURES_LISTED_VIEW_TITLES setting below.

.. note:: This fine-grained control requires FlexMeasures version 0.6.0

Default: ``["dashboard"]``


FLEXMEASURES_MENU_LISTED_VIEW_ICONS
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

A dictionary containing a Font Awesome icon name for each view name listed in the menu.
For example, ``{"freezer-view": "snowflake-o"}`` puts a snowflake icon (|snowflake-o|) next to your freezer-view menu item.

Default: ``{}``

.. note:: This setting was introduced in FlexMeasures version 0.6.0


FLEXMEASURES_MENU_LISTED_VIEW_TITLES
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

A dictionary containing a string title for each view name listed in the menu.
For example, ``{"freezer-view": "Your freezer"}`` lists the freezer-view in the menu as "Your freezer".

Default: ``{}``

.. note:: This setting was introduced in FlexMeasures version 0.6.0


FLEXMEASURES_HIDE_NAN_IN_UI
^^^^^^^^^^^^^^^^^^^^^^^^^^^

Whether to hide the word "nan" if any value in metrics tables is ``NaN``.

Default: ``False``

RQ_DASHBOARD_POLL_INTERVAL
^^^^^^^^^^^^^^^^^^^^^^^^^^

Interval in which viewing the queues dashboard refreshes itself, in milliseconds.

Default: ``3000`` (3 seconds) 


FLEXMEASURES_ASSET_TYPE_GROUPS
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

How to group asset types together, e.g. in a dashboard.

Default: ``{"renewables": ["solar", "wind"], "EVSE": ["one-way_evse", "two-way_evse"]}``

FLEXMEASURES_JS_VERSIONS
^^^^^^^^^^^^^^^^^^^^^^^^

Versions of the UI's JavaScript and CSS libraries to load, in place of the versions listed in ``flexmeasures/ui/utils/vendor_assets.py``.
Only list the libraries you want to differ, as a listed version stays in place when an upgrade of FlexMeasures bumps that library.
A library's key maps to its version, optionally together with the SHA-256 hashes of its files:

.. code-block:: python

    FLEXMEASURES_JS_VERSIONS = {
        # A version only: browsers load the library from its CDN without checking it.
        "vega": "5.33.1",
        # A version and the hash of the library's one file.
        "vegaembed": ("6.26.0", "<sha256>"),
        # A version and the hash of each of the library's files.
        "leaflet": ("1.9.5", {"dist/leaflet.css": "<sha256>", "dist/leaflet-src.min.js": "<sha256>", ...}),
    }

With hashes, browsers check each file they load from a CDN, and the library can be served by FlexMeasures itself (see :ref:`install-ui-libraries`).
FlexMeasures expects another version to have the same files as the listed one.
This prints the setting for another version, with the hashes of its files:

.. code-block:: bash

   $ python -m flexmeasures.ui.utils.fetch_vendor_assets --print-hashes vega --version 5.33.1

Default: ``{}``

FLEXMEASURES_FETCH_UI_LIBRARIES
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Whether FlexMeasures fetches the files of the UI's JavaScript and CSS libraries which it is missing, so that it serves them itself rather than browsers loading them from CDNs.
The first request that a web server process serves starts the download, in the background (see :ref:`install-ui-libraries`).

Default: ``True``


Timing
------

FLEXMEASURES_TIMEZONE
^^^^^^^^^^^^^^^^^^^^^

Timezone in which the platform operates. This is useful when datetimes are being localized.

Default: ``"Asia/Seoul"``


FLEXMEASURES_JOB_TTL
^^^^^^^^^^^^^^^^^^^^^^^^^

Time to live for jobs (e.g. forecasting, scheduling) in their respective queue.

A job that is passed this time to live might get cleaned out by Redis' memory manager.

Default: ``timedelta(days=1)``

FLEXMEASURES_DEFAULT_JOB_TIMEOUT
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Default timeout for jobs (e.g. forecasting, scheduling, ingestion and reporting), expressed as a fixed ISO 8601 duration.
Jobs that exceed this timeout are moved to RQ's failed queue.

Default: ``timedelta(seconds=180)`` (``"PT180S"``)

FLEXMEASURES_JOB_TIMEOUT
^^^^^^^^^^^^^^^^^^^^^^^^

Timeouts per queue, expressed as fixed ISO 8601 durations.
Queue-specific values override ``FLEXMEASURES_DEFAULT_JOB_TIMEOUT``.
Supported queue names are ``forecasting``, ``scheduling``, ``ingestion`` and ``reporting``.

Example: ``{"forecasting": "PT2M", "scheduling": "PT5M", "ingestion": "PT30S", "reporting": "PT10M"}``

Default: ``{}``

FLEXMEASURES_JOB_CACHE_TTL
^^^^^^^^^^^^^^^^^^^^^^^^^^

Time to live for the job caching keys in seconds. The default value of 1h responds to the reality that within an hour, there is not
much change, other than the input arguments, that justifies recomputing the schedules.

In an hour, we will have more accurate forecasts available and the situation of the power grid
might have changed (imbalance prices, distribution level congestion, activation of FCR or aFRR reserves, ...).

Set a negative value to persist forever.

.. warning::
    Keep in mind that unless a proper clean up mechanism is set up, the number of
    caching keys will grow with time if the TTL is set to a negative value.

Default: ``3600``


Data
----

.. _overwrite-config:

FLEXMEASURES_ALLOW_DATA_OVERWRITE
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Whether to allow overwriting existing data when saving data to the database.

Default: ``False``


FLEXMEASURES_MAX_SENSOR_DATA_INGESTION_BYTES
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Maximum request body size for sensor data posted to the sensor data API, both for JSON data and file uploads.
Unless you set ``MAX_CONTENT_LENGTH`` (see below), this also limits the body of any other request.
Set to ``None`` to disable this FlexMeasures-specific limit.
The limit also applies to bodies sent without a ``Content-Length`` header (chunked transfer encoding).

Default: ``3 * 1024 * 1024``

MAX_CONTENT_LENGTH
^^^^^^^^^^^^^^^^^^

Flask's maximum request body size, for every request. Larger requests are answered with ``413 (Payload Too Large)``.
If you do not set it, it is the same as ``FLEXMEASURES_MAX_SENSOR_DATA_INGESTION_BYTES``, so that one setting limits all request bodies (raising that limit raises this one too).
Set it yourself to give other requests another limit, or to ``None`` to disable it (e.g. if your reverse proxy limits request bodies already).

Default: ``FLEXMEASURES_MAX_SENSOR_DATA_INGESTION_BYTES``
FLEXMEASURES_MAX_REPEATED_SENSOR_VALUES
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Maximum number of values that one request to the sensor data API may expand to, when it asks to repeat its values (with ``repeat`` and ``until``).
Such a request is small, so the request size limit above does not bound what it saves.
A year of 15-minute values (about 35,000) fits within the default.
Set to ``None`` to disable this limit (repeating stays limited to one year).

Default: ``100000``

.. _datasource_config:

FLEXMEASURES_DEFAULT_DATASOURCE
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The default DataSource of the resulting data from `DataGeneration` classes.

Default: ``"FlexMeasures"``


Scheduling
----------

.. _solver-config:

FLEXMEASURES_LP_SOLVER
^^^^^^^^^^^^^^^^^^^^^^

The scheduling solver backend.

The default, ``"highspy"``, builds the scheduling problem directly with the `HiGHS <https://highs.dev/>`_ Python API (``highspy``, which is installed with FlexMeasures).
This bypasses the `pyomo library <http://www.pyomo.org/>`_ and is much faster to construct, while solving the exact same problem.

Any other value is interpreted as the name of a Pyomo solver interface (the model is then built with Pyomo, which calls the solver).
Potential values might be ``cbc``, ``cplex``, ``glpk`` or ``appsi_highs``. Consult `the Pyomo documentation <https://pyomo.readthedocs.io/en/stable/solving_pyomo_models.html#supported-solvers>`_ to learn more.
We have tested FlexMeasures with `HiGHS <https://highs.dev/>`_ (both via ``highspy`` and via ``appsi_highs``) and `Cbc <https://coin-or.github.io/Cbc/intro>`_.
Note that a separate solver installation is only needed for external solvers such as ``cbc`` — both HiGHS-based choices (``highspy`` and ``appsi_highs``) rely on the ``highspy`` package that is installed together with FlexMeasures. Read more at :ref:`installing-a-solver`.

Default: ``"highspy"``


FLEXMEASURES_LP_SOLVER_OPTIONS
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Solver options passed to the scheduling solver, overriding the defaults FlexMeasures sets itself. Use this to tune the solver without patching code, for example to trade optimality for speed::

    FLEXMEASURES_LP_SOLVER_OPTIONS = {"mip_rel_gap": "1e-4"}

HiGHS writes its log straight to the console, bypassing FlexMeasures' logging, so FlexMeasures switches it off (``output_flag``) unless ``LOGGING_LEVEL`` is ``DEBUG``.
Set ``output_flag`` here to override that either way.

Within a job, HiGHS stops before the job times out (see ``FLEXMEASURES_JOB_TIMEOUT``), leaving 10% of the timeout (at least 10 seconds) for the rest of the job, and returns the best schedule it found by then.
A ``time_limit`` set here applies only where it is shorter.

Under ``appsi_highs`` (and Pyomo's other appsi solvers), FlexMeasures likewise shows the solver's output on stdout without passing it through its log handlers,
because Pyomo captures that output and log handlers writing to the console would feed it back into the capture, which can hang a worker.
One difference: ``appsi_highs`` applies the options only after HiGHS has printed its banner, so ``output_flag`` cannot suppress the banner there.
Bypassing the log handlers also means the solver's output no longer reaches FlexMeasures' log file.
To keep a HiGHS log in a file, set HiGHS' own ``log_file`` option here, together with ``"output_flag": "true"`` unless ``LOGGING_LEVEL`` is ``DEBUG``, since HiGHS writes nothing to that file while ``output_flag`` is off.

When the solver is HiGHS, FlexMeasures validates these against the installed HiGHS build and raises on an unknown option name, an invalid value, or a feature the build lacks. This matters because Pyomo's ``appsi_highs`` interface otherwise applies solver options without checking whether HiGHS accepted them, so a typo would be silently ignored.

.. note:: HiGHS initializes its thread scheduler once per process. Setting ``threads`` or ``parallel`` therefore only affects the first solve in a worker process; later solves fail with ``global scheduler has already been initialized`` and return no schedule. FlexMeasures logs a warning if you set either.

Default: ``{}``


FLEXMEASURES_PLANNING_TTL
^^^^^^^^^^^^^^^^^^^^^^^^^

Time to live for schedule UUIDs of successful scheduling jobs. Set a negative timedelta to persist forever.

Default: ``timedelta(days=7)``


.. _planning_horizon_config:

FLEXMEASURES_PLANNING_HORIZON
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The default horizon for making schedules.
API users can set a custom duration if they need to.

Default: ``timedelta(days=2)``


FLEXMEASURES_MAX_PLANNING_HORIZON
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The maximum horizon for making schedules.
API users are not able to request longer schedules.
Can be set to a specific ``datetime.timedelta`` or to an integer number of planning steps, where the duration of a planning step is equal to the resolution of the applicable power sensor.
Set to ``None`` to forgo this limitation altoghether.

Default: ``2520`` (e.g. 7 days for a 4-minute resolution sensor, 105 days for a 1-hour resolution sensor)


.. _fallback-redirect-config:

FLEXMEASURES_FALLBACK_REDIRECT
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Control how the API handles a failed scheduling job when a custom scheduler has computed a fallback schedule.

FlexMeasures' built-in storage scheduler no longer computes fallback schedules, but custom schedulers may still define fallback schedulers.

If ``True``, the API returns ``HTTP status 303 (See Other)`` with a ``Location`` header pointing to the fallback schedule endpoint.
Clients must follow this redirect themselves to obtain the fallback schedule (see :ref:`api_see_other`).

If ``False``, the API transparently follows the fallback job and returns the fallback schedule directly in the response.

Default: ``False``


SQLAlchemy
----------

This is only a selection of the most important settings.
See `the Flask-SQLAlchemy Docs <https://flask-sqlalchemy.palletsprojects.com/en/master/config>`_ for all possibilities.

SQLALCHEMY_DATABASE_URI (**)
^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Connection string to the postgres database, format: ``postgresql://<user>:<password>@<host-address>[:<port>]/<db>``

Default: ``None``

.. note:: This setting is also recognized as environment variable.


SQLALCHEMY_ENGINE_OPTIONS
^^^^^^^^^^^^^^^^^^^^^^^^^

Configuration of the SQLAlchemy engine.

Default:

.. code-block:: python

   {
       "pool_recycle": 299,
       "pool_pre_ping": True,
       "connect_args": {"options": "-c timezone=utc"},
   }


SQLALCHEMY_TEST_DATABASE_URI
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

When running tests (``uv run poe test``), the default database URI is set in ``utils.config_defaults.TestingConfig``.
You can use this setting to overwrite that URI and point the tests to an (empty) database of your choice. 

.. note:: This setting is only supported as an environment variable, not in a config file, and only during testing.



Security
--------

Settings to ensure secure handling of credentials and data.

For Flask-Security and Flask-Cors (setting names start with "SECURITY" or "CORS"), this is only a selection of the most important settings.
See `the Flask-Security Docs <https://flask-security-too.readthedocs.io/en/stable/configuration.html>`_ as well as the `Flask-CORS docs <https://flask-cors.readthedocs.io/en/latest/configuration.html>`_ for all possibilities.

SECRET_KEY (**)
^^^^^^^^^^^^^^^

Used to sign user sessions and also as extra salt (a.k.a. pepper) for password salting if ``SECURITY_PASSWORD_SALT`` is not set.
This is actually part of Flask - but is also used by Flask-Security to sign all tokens.

It is critical this is set to a strong value. For python3 consider using: ``secrets.token_urlsafe()``
You can also set this in a file (which some Flask tutorials advise).

.. note:: Leave this setting set to ``None`` to get more instructions when you attempt to run FlexMeasures.

Default: ``None``


.. _security_two_factor:

SECURITY_TWO_FACTOR
^^^^^^^^^^^^^^^^^^^

Whether to require :abbr:`2FA (two-factor authentication)` when users log in to the UI.
When enabled, FlexMeasures uses :abbr:`TOTP (time-based one-time password)` codes (currently via email).

Strongly recommended for production. FlexMeasures logs a warning on startup if this is left ``False`` in a production environment.
See :ref:`installation_two_factor` for a short setup walkthrough, and set ``SECURITY_TOTP_SECRETS`` when enabling 2FA.

This setting is also recognized as an environment variable.

Default: ``False``

SECURITY_TWO_FACTOR_ENABLED_METHODS
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Which 2FA methods are enabled. FlexMeasures currently supports ``email``; authenticator-app support may be added later.
Enabling ``authenticator`` anyway requires installing ``qrcode``.

Default: ``["email"]``

SECURITY_TWO_FACTOR_ALWAYS_VALIDATE
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

When ``True``, users must complete 2FA on every login.
Set to ``False`` (together with ``SECURITY_TWO_FACTOR_LOGIN_VALIDITY``) if you want to skip re-validation for a limited time after a successful 2FA check (useful for testing or lower-friction deployments).

Default: ``True``

SECURITY_TWO_FACTOR_LOGIN_VALIDITY
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

How long a successful 2FA validation remains valid when ``SECURITY_TWO_FACTOR_ALWAYS_VALIDATE`` is ``False``.
A duration such as ``"1 week"`` or ``"7 days"``, or an ISO 8601 duration such as ``"P1W"`` (in units of a fixed length, so no months or years).

Default: ``"1 week"``

FLEXMEASURES_ALLOW_PASSWORD_TOKENS_WITH_2FA
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

When ``SECURITY_TWO_FACTOR`` is enabled, users who log in with a second factor cannot get an API token from ``/api/requestAuthToken`` with their email and password alone, as that would skip the second factor.
They log in first (completing the second factor), and then request a token from that session.
Set this to ``True`` to allow password-only token requests again, for instance while API clients of such users still authenticate with a password.

Default: ``False``

SECURITY_TWO_FACTOR_RESCUE_MAIL
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Email address users can contact when they cannot complete the second authentication step
(for example, if they lost access to their email inbox used for TOTP codes).

By default this falls back to the address part of ``MAIL_DEFAULT_SENDER``, which is often a no-reply address — set an address where hosts can actually help users.

Default: address from ``MAIL_DEFAULT_SENDER`` (if configured as a ``(name, email)`` tuple), otherwise ``None``

SECURITY_TOTP_ISSUER
^^^^^^^^^^^^^^^^^^^^

Issuer label shown in authenticator apps and related TOTP metadata.

Default: ``"FlexMeasures"``


.. _security_totp_secrets:

SECURITY_TOTP_SECRETS
^^^^^^^^^^^^^^^^^^^^^

A dictionary with secrets used to sign :abbr:`TOTP (time-based one-time password)` tokens.
For example, ``{"1": "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"}``.
Required when ``SECURITY_TWO_FACTOR`` is enabled.

Default: ``None``

.. note:: Leave this setting set to ``None`` to get more instructions when you attempt to run FlexMeasures.
          This setting is also recognized as environment variable.

SECURITY_PASSWORD_SALT
^^^^^^^^^^^^^^^^^^^^^^

Extra password salt (a.k.a. pepper)

Default: ``None`` (falls back to ``SECRET_KEY``\ )

SECURITY_RETURN_GENERIC_RESPONSES
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Answer login, "forgot password" and other authentication forms alike, whether or not a user with the given email address exists, so the answers don't reveal who has an account.
``/api/requestAuthToken`` likewise answers ``401`` for an unknown email address, as for a wrong password.

Default: ``True``

SECURITY_PASSWORD_LENGTH_MIN
^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Minimum length of a new password, when users set or reset their password and when ``flexmeasures add user`` creates one.
Existing passwords keep working.

Default: ``12``

.. _flexmeasures_secrets_encryption_keys:

FLEXMEASURES_SECRETS_ENCRYPTION_KEYS
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Keyring (dictionary with key IDs mapped to key material), used to encrypt and decrypt
connection secrets stored for accounts and assets. This follows the same shape
as ``SECURITY_TOTP_SECRETS``, for example
``{"1": "old-secret", "2": "current-secret"}``.

Newly encrypted values use the highest numeric key ID in this dictionary, or
the last key ID in lexical order if the IDs are not numeric. Keep previous keys
in this dictionary until all stored secrets have been re-encrypted with the
current key.

This setting must be configured before connection secrets can be stored or decrypted.

Default: ``None``

SECURITY_TOKEN_AUTHENTICATION_HEADER
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Name of the header which carries the auth bearer token in API requests.

.. warning:: If you change this, make sure your API clients know about this! For instance, `FlexMeasures Client <https://github.com/FlexMeasures/flexmeasures-client>`_. expects the default.

Default: ``Authorization``

SECURITY_TOKEN_MAX_AGE
^^^^^^^^^^^^^^^^^^^^^^

Maximal age of security tokens in seconds.

.. note:: Token expiration time can be user-specific, see `SECURITY_TOKEN_EXPIRE_TIMESTAMP <https://flask-security-too.readthedocs.io/en/stable/configuration.html#SECURITY_TOKEN_EXPIRE_TIMESTAMP>`_.

Default: ``60 * 60 * 6``  (six hours)

.. _refresh_token_family_limit:

FLEXMEASURES_REFRESH_TOKEN_FAMILY_LIMIT
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Maximum number of active API refresh-token families per user. Each opt-in login creates
one family; rotating its refresh token does not create another. Revoked or expired API
families are removed when that user next opts in. A login at the limit returns HTTP 409
without revoking existing families. The value must be a positive integer and can also be
set as an environment variable. See :ref:`api_refresh_tokens` for client guidance.

Default: ``1000``

.. _refresh_token_reuse_grace_period:

FLEXMEASURES_REFRESH_TOKEN_REUSE_GRACE_PERIOD
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Number of seconds after a refresh-token rotation in which the previous refresh token is accepted once more,
so that a client which lost the refresh response can retry.
Such a retry returns the same replacement refresh token as the rotation did, and does not rotate it again.
A second retry, or a retry after this period, revokes the token family, as any other reuse does.
Set it to zero to revoke the family on any reuse.
The value must be a non-negative integer and can also be set as an environment variable.
See :ref:`api_refresh_tokens` for client guidance.

Default: ``60``

SESSION_COOKIE_SECURE, SESSION_COOKIE_SAMESITE, REMEMBER_COOKIE_SECURE, REMEMBER_COOKIE_SAMESITE, REMEMBER_COOKIE_DURATION
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Attributes of the cookies that keep users logged in to the UI (the `Flask <https://flask.palletsprojects.com/en/stable/config/#SESSION_COOKIE_SECURE>`_ session cookie and the `Flask-Login <https://flask-login.readthedocs.io/en/latest/#cookie-settings>`_ "remember me" cookie).
FlexMeasures sets both cookies with ``SameSite=Lax`` and ``HttpOnly``, and keeps the "remember me" cookie for two weeks.
With :ref:`FLEXMEASURES_FORCE_HTTPS <force_https>` on, both cookies are also ``Secure``, so browsers only send them over HTTPS.
Setting ``SESSION_COOKIE_SECURE`` or ``REMEMBER_COOKIE_SECURE`` yourself (to ``True`` or ``False``) overrides this.

Defaults: ``SameSite`` ``"Lax"``, ``Secure`` as ``FLEXMEASURES_FORCE_HTTPS``, ``REMEMBER_COOKIE_DURATION`` ``timedelta(days=14)``.

SECURITY_TRACKABLE
^^^^^^^^^^^^^^^^^^

Whether to track user statistics. Turning this on requires certain user fields.
FlexMeasures does not use this feature, but does track when a user was last seen and their number of logins.

Default: ``False``

CORS_ORIGINS
^^^^^^^^^^^^

Allowed cross-origins. Set to "*" to allow all. For development (e.g. JavaScript on localhost) you might use "null" in this list.

Default: ``[]``

CORS_RESOURCES:
^^^^^^^^^^^^^^^

FlexMeasures resources which get cors protection. This can be a regex, a list of them or a dictionary with all possible options.

Default: ``[r"/api/*"]``

CORS_SUPPORTS_CREDENTIALS
^^^^^^^^^^^^^^^^^^^^^^^^^

Allows users to make authenticated requests. If true, injects the Access-Control-Allow-Credentials header in responses. This allows cookies and credentials to be submitted across domains.

.. note::  This option cannot be used in conjunction with a “*” origin.

Default: ``True``

CORS_EXPOSE_HEADERS
^^^^^^^^^^^^^^^^^^^

Response headers which JavaScript on an allowed cross-origin (see ``CORS_ORIGINS``) may read.
FlexMeasures exposes the ``ETag`` of an asset's or sensor's attributes, which a client sends back in ``If-Match`` when it updates them.

Default: ``["ETag"]``


.. _force_https:

FLEXMEASURES_FORCE_HTTPS
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Set to ``True`` if all requests should be forced to be HTTPS.
FlexMeasures then redirects requests made via ``http://`` to ``https://``, unless the app runs in debug mode or the request carries ``X-Forwarded-Proto: https``, as a reverse proxy that handles HTTPS sets it.
The redirect comes from Flask-SSLify, so its own settings, such as ``SSLIFY_SKIPS`` for paths that should not be redirected, apply as well.
This setting also covers cookies: the login cookies are then marked ``Secure``, unless you set ``SESSION_COOKIE_SECURE`` or ``REMEMBER_COOKIE_SECURE`` yourself.
FlexMeasures reads this setting from the config file only, not from an environment variable.

Default: ``False``


FLEXMEASURES_ENFORCE_SECURE_CONTENT_POLICY
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

When ``FLEXMEASURES_ENFORCE_SECURE_CONTENT_POLICY`` is set to ``True``, the ``<meta>`` tag with the ``Content-Security-Policy`` directive, specifically ``upgrade-insecure-requests``, is included in the HTML head. This directive instructs the browser to upgrade insecure requests from ``http`` to ``https``. One example of a use case for this is if you have a load balancer in front of FlexMeasures, which is secured with a certificate and only accepts https.

Default: ``False``


FLEXMEASURES_SECURITY_HEADERS
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

HTTP headers FlexMeasures adds to every response, unless the response already sets them.
The defaults keep browsers from guessing content types (``nosniff``), keep other sites from framing FlexMeasures pages (clickjacking), and keep full URLs out of the ``Referer`` header sent to other sites.
The ``Content-Security-Policy`` default only restricts framing; it does not restrict scripts, as the UI uses inline scripts.
Set a header to ``None`` to leave it out (e.g. when your reverse proxy adds it already), or change its value, e.g. to allow framing by another site you trust.
HSTS (``Strict-Transport-Security``) is added when :ref:`force_https` is ``True``.

Default:

.. code-block:: python

    {
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "SAMEORIGIN",
        "Content-Security-Policy": "frame-ancestors 'self'",
        "Referrer-Policy": "strict-origin-when-cross-origin",
    }


TRUSTED_HOSTS
^^^^^^^^^^^^^^

A Flask setting you should use to prevent host header poisoning. Read more at :ref:`security-best-practices-for-hosts`.

Leaving this unset means any ``Host`` header is accepted, so FlexMeasures warns about it on startup.

As a list in your config file, or as a comma-separated environment variable:

.. code-block:: python

    TRUSTED_HOSTS = ["flexmeasures.example.com", "10.0.0.5"]

.. code-block:: bash

    TRUSTED_HOSTS="flexmeasures.example.com,10.0.0.5"

Entries starting with a dot match all subdomains, so ``".example.com"`` also matches ``api.example.com``. Ports are ignored when matching.

In the ``development`` environment, loopback hosts are trusted by default, so no warning is shown there. Reaching a development server under another name, for instance by its LAN address from a phone or through a tunnel, means listing that name here as well. Rejected requests say which host was not trusted.

Default: ``None``, except in the ``development`` environment, where it is ``["localhost", ".localhost", "127.0.0.1", "[::1]"]``


.. _mail-config:

Mail
----

For FlexMeasures to be able to send email to users (e.g. for resetting passwords), you need an email account which can do that (e.g. GMail).

This is only a selection of the most important settings.
See `the Flask-Mail Docs <https://flask-mail.readthedocs.io/en/latest/#configuring-flask-mail>`_ for others.

.. note:: The mail settings are also recognized as environment variables.

MAIL_SERVER (*)
^^^^^^^^^^^^^^^

Email name server domain.

Default: ``"localhost"``

MAIL_PORT (*)
^^^^^^^^^^^^^

SMTP port of the mail server.

Default: ``25``

MAIL_USE_TLS
^^^^^^^^^^^^

Whether to use TLS.

Default: ``False``

MAIL_USE_SSL
^^^^^^^^^^^^

Whether to use SSL.

Default: ``False``

MAIL_USERNAME (*)
^^^^^^^^^^^^^^^^^

Login name of the mail system user.

Default: ``None``

MAIL_DEFAULT_SENDER (*)
^^^^^^^^^^^^^^^^^^^^^^^

Tuple of shown name of sender and their email address.

.. note:: Some recipient mail servers will refuse emails for which the shown email address (set under ``MAIL_DEFAULT_SENDER``) differs from the sender's real email address (registered to ``MAIL_USERNAME``).
         Match them to avoid ``SMTPRecipientsRefused`` errors.

Default:

.. code-block:: python

   (
       "FlexMeasures",
       "no-reply@example.com",
   )

MAIL_PASSWORD
^^^^^^^^^^^^^^^^^^^^^^^

Password of mail system user.

Default: ``None``


.. _monitoring:

Monitoring
-----------

Monitoring potential problems in FlexMeasure's operations.


SENTRY_DSN
^^^^^^^^^^^^

Set tokenized URL, so errors will be sent to Sentry when ``app.env`` is not in `debug` or `testing` mode.
E.g.: ``https://<examplePublicKey>@o<something>.ingest.sentry.io/<project-Id>``

Default: ``None``

.. note:: This setting is also recognized as environment variable.


FLEXMEASURES_SENTRY_CONFIG
^^^^^^^^^^^^^^^^^^^^^^^^^^^

A dictionary with values to configure reporting to Sentry. Some options are taken care of by FlexMeasures (e.g. environment and release), but not all.
See `here <https://docs.sentry.io/platforms/python/configuration/options/>_` for a complete list.

By default, FlexMeasures sends no personal data to Sentry: an event about a request names only the id of the logged-in user,
tags it with their account id (``account_id``), and adds links to the user's and the account's pages on your FlexMeasures platform (under the ``flexmeasures`` context).
Following these links requires logging in to FlexMeasures, so Sentry holds no names or email addresses.
To also send their email address and username, the client's IP address, cookies and request headers, set ``"send_default_pii": True`` here
(and make sure your agreement with Sentry covers that).
FlexMeasures passes this choice on to the installed sentry-sdk: as ``send_default_pii`` to sentry-sdk 2, and as ``data_collection`` to sentry-sdk 3,
which no longer accepts ``send_default_pii``. To fine-tune what sentry-sdk 3 collects, set ``data_collection`` here yourself; FlexMeasures then passes it on unchanged.
Other options that sentry-sdk 3 no longer accepts (such as ``profiles_sample_rate``, ``enable_tracing`` or ``include_local_variables``) stop FlexMeasures from starting, so remove them when upgrading.

Default: ``{}``


FLEXMEASURES_DO_NOT_SEND_NOTFOUND_TO_SENTRY
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

If ``True``, 404 (Not Found) errors will not be forwarded to Sentry. Online platforms see many automated scans for known vulnerable paths,
so without this filter, 404 errors can inflate Sentry error budgets unnecessarily.

Default: ``True``


FLEXMEASURES_SENTRY_DAILY_RATE_LIMIT
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Set a positive integer to limit the number of error events sent to Sentry per
UTC calendar day. The event count is shared between FlexMeasures processes
through Redis. If Redis is unavailable, events are sent without rate limiting.

.. note::
   This limit is applied before Sentry's error sampling. If ``sample_rate`` or
   ``error_sampler`` is configured through ``FLEXMEASURES_SENTRY_CONFIG``,
   events that are later sampled out still count towards the limit. The number
   of events actually sent to Sentry may therefore be lower than the configured
   limit.

Default: ``None`` (no rate limit)

.. note:: This setting is also recognized as environment variable.


FLEXMEASURES_TASK_CHECK_AUTH_TOKEN
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Token which external services can use to check on the status of recurring tasks within FlexMeasures.
They send it in the ``Authorization`` header. Leave it unset (or empty) to switch these checks off.

Default: ``None``


.. _monitoring_mail_recipients:
.. _default_monitoring_mail_recipients:

FLEXMEASURES_DEFAULT_MONITORING_MAIL_RECIPIENTS
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

E-mail addresses to send monitoring alerts to from the CLI tasks ``flexmeasures monitor latest-run``, ``flexmeasures monitor last-seen`` and ``flexmeasures monitor automations`` if no explicit user recipients are given. For example ``["fred@one.com", "wilma@two.com"]``.

Default: ``[]``


.. _monitor_automations_stuck_after:

FLEXMEASURES_MONITOR_AUTOMATIONS_STUCK_AFTER
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

How long an automation run may execute before ``flexmeasures monitor automations`` reports it as stuck, for instance because the worker running its job died.
Its ``--stuck-after-minutes`` option overrides this setting.

Default: ``timedelta(hours=6)``

.. _monitor_automations_not_started_after:

FLEXMEASURES_MONITOR_AUTOMATIONS_NOT_STARTED_AFTER
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

How long the jobs of an automation run may wait in their queues before ``flexmeasures monitor automations`` reports that no worker started any of them,
for instance because no worker is running, or none listens to the queue the jobs went to. The digest names those queues.
Its ``--not-started-after-minutes`` option overrides this setting.

Default: ``timedelta(minutes=30)``

.. _monitor_automations_not_dispatched_after:

FLEXMEASURES_MONITOR_AUTOMATIONS_NOT_DISPATCHED_AFTER
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

How long a run of an active automation may be due before ``flexmeasures monitor automations`` reports that it was not dispatched,
which most likely means that ``flexmeasures jobs run-automations`` is not running (it should run every minute, for instance from cron).
Each automation is reported once per outage, that is, until a runner dispatches one of its runs again.
Its ``--not-dispatched-after-minutes`` option overrides this setting.

Default: ``timedelta(minutes=15)``

.. _base_url:

FLEXMEASURES_BASE_URL
^^^^^^^^^^^^^^^^^^^^^

Where this server is reached on the web, for instance ``"https://ems.example.com"``.
Emails sent from the CLI, outside of any request, use it to link to the web pages they are about.
For instance, the digest of ``flexmeasures monitor automations`` links each failing automation to the Automations page of its asset.
Without it, these emails carry no links.

Default: ``None``


.. _redis-config:

Redis
-----

FlexMeasures uses the Redis database to support our forecasting and scheduling job queues.

.. note:: The redis settings are also recognized as environment variables.


FLEXMEASURES_REDIS_URL (*)
^^^^^^^^^^^^^^^^^^^^^^^^^^

URL of redis server.

Default: ``"localhost"``

FLEXMEASURES_REDIS_PORT (*)
^^^^^^^^^^^^^^^^^^^^^^^^^^^

Port of redis server.

Default: ``6379``

FLEXMEASURES_REDIS_DB_NR (*)
^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Number of the redis database to use (Redis per default has 16 databases, numbered 0-15)

Default: ``0``

FLEXMEASURES_REDIS_PASSWORD (*)
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Password of the redis server.

Default: ``None``

.. _rate-limiting-config:

API rate limiting
-----------------

The settings below rate-limit the API server-wide. They can be overridden per account, by putting the account on
a plan. Read more at :ref:`plans-and-rate-limiting`.

RATELIMIT_ENABLED
^^^^^^^^^^^^^^^^^

Whether to rate-limit the API at all. Set this to ``False`` to turn rate limiting off.

Default: ``True``

FLEXMEASURES_API_DEFAULT_RATE_LIMIT
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

How often a client may call the API. This is one budget for the whole API, counted per account (or per IP address,
if unauthenticated), so that all users and integrations of an account share it. A consultant counts against their own
account, also when acting on a client account's assets. The health endpoints are exempt, so that monitoring cannot lock
itself out.
The calls which the UI makes with a user's session do not spend this budget, but ``FLEXMEASURES_UI_RATE_LIMIT``.

Default: ``"500 per minute"``

FLEXMEASURES_UI_RATE_LIMIT
^^^^^^^^^^^^^^^^^^^^^^^^^^

How often the UI may call the API on behalf of a user who is logged in.
The UI's pages fetch the data they show from the API, using the user's session rather than an API token,
and those requests count against this budget, one per user, rather than against the account's ``FLEXMEASURES_API_DEFAULT_RATE_LIMIT``.
That way, an integration which uses up its account's budget does not lock the account's users out of the UI,
and browsing the UI does not spend the budget the account's integrations need.
Plans do not change this budget (see :ref:`rate-limiting-plans`).

The setting holds one limit, like ``"100 per minute"``. FlexMeasures refuses to start with a setting it cannot read,
or with one which holds several limits (Flask-Limiter's notation for that, separated by semicolons, is not supported).

Default: ``"100 per minute"``

FLEXMEASURES_API_TRIGGER_RATE_LIMIT
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

How often a client may trigger a schedule, forecast or report. This is the expensive work, so this limit is stricter
than the default one. The trigger endpoints share this budget, so all three kinds of computation draw on the same one.
It is counted per account, so all users and assets of an account share it, too.
Like the default limit, it holds one limit.

Default: ``"10 per 5 minutes"``

Creating an automation through the API counts against this budget, too.

FLEXMEASURES_AUTOMATION_MIN_INTERVAL
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The shortest time between two runs of an automation, as set up through the API by users other than admins, per automation type.
An automation whose cron expression can run more often (e.g. ``"* * * * *"`` or ``"*/5 * * * *"``) is refused when it is created, or when its cron expression is changed.
Admins, and automations set up through the CLI, are not held to this.

The setting maps automation types to their minimum interval, or the queue their jobs go to, so that ``"ingestion"`` also holds for automation types added by plugins that import data.
A type's own key goes before the key of its queue, and types named neither way get the ``"default"`` interval.
A single ``timedelta`` is also accepted, and then holds for all types.

Default:

.. code-block:: python

    {
        "default": timedelta(minutes=15),
        "scheduling": timedelta(minutes=15),
        "forecasting": timedelta(hours=1),
        "reporting": timedelta(minutes=15),
        "ingestion": timedelta(minutes=1),
    }

.. _automation_dblogs_ttl:

FLEXMEASURES_AUTOMATION_DBLOGS_TTL
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

How long to keep the records of automation runs (with their attempts and jobs) in the database, per automation type.
Once an hour, ``flexmeasures jobs run-automations`` deletes the runs that were scheduled longer ago, so that these tables stop growing.
It keeps the latest run of each automation, any run that is still being dispatched,
and any failed or stuck run of a monitored automation that ``flexmeasures monitor automations`` has not reported yet,
including a run whose jobs no worker started.
A run that never finished is deleted once it is older than this, as by then nothing will finish it.

The setting maps automation types to how long their runs are kept, or the queue their jobs go to, so that ``"ingestion"`` also holds for automation types added by plugins that import data.
A type's own key goes before the key of its queue, and types named neither way get the ``"default"`` time-to-live.
``None`` keeps the runs of a type forever, and without a ``"default"``, the runs of types the setting does not name are kept forever, too.
A single ``timedelta`` is also accepted, and then holds for all types, and ``None`` switches pruning off.

Default:

.. code-block:: python

    {
        "default": timedelta(days=60),
        "scheduling": timedelta(days=90),
        "forecasting": timedelta(days=60),
        "reporting": timedelta(days=60),
        "ingestion": timedelta(days=14),
    }

FLEXMEASURES_AUTHENTICATION_FAILURE_LIMIT
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

How many attempts to authenticate as one email address are allowed from one client address: passwords on the login form and on ``/api/requestAuthToken``,
and two-factor codes. Each attempt is counted before the credentials are checked, and a successful login or token request clears the count.
Once the count is used up, further attempts for that email address from that client address are refused (with status 429) until the window ends,
whether the password is right or not. Addresses without an account are counted the same way, so the answer does not reveal which addresses have one.

Because the count is per client address, someone guessing at an account does not lock its owner, or scripts fetching tokens from elsewhere, out.
Behind a reverse proxy, every client has the proxy's address unless :ref:`trusted_proxies_config` is set; until then, all clients share one count per email address,
and anyone who knows an email address can keep its owner (including API scripts) from logging in. Raise this limit to soften that.

The counts are kept in the rate limiter's storage (Redis), and are not applied when rate limiting is switched off (``RATELIMIT_ENABLED``).

Default: ``"10 per 15 minutes"``

FLEXMEASURES_AUTHENTICATION_FAILURE_CEILING
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

How many attempts to authenticate as one email address are allowed from all client addresses together, against guessing from many addresses at once.
It works like ``FLEXMEASURES_AUTHENTICATION_FAILURE_LIMIT``. Someone who uses this up (from many addresses) keeps the account's owner from logging in until the window ends.

Default: ``"100 per hour"``

.. _trusted_proxies_config:

FLEXMEASURES_TRUSTED_PROXIES
^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The number of reverse proxies (e.g. nginx) in front of FlexMeasures that set ``X-Forwarded-For``.
FlexMeasures then takes the client address from that header (the entry that many places from the end), rather than the proxy's own address.
This address is used for counting failed logins, for limiting unauthenticated API calls, and in log lines.
Only set it if every request passes through that many proxies, which each append to ``X-Forwarded-For``; otherwise clients can make up their address.

Default: ``0`` (use the address of the direct peer)

FLEXMEASURES_PASSWORD_RECOVERY_LIMIT
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

How many password recovery requests (the "forgot password" form) are allowed per email address,
so that the form cannot be used to flood someone's inbox.

Default: ``"5 per hour"``

Demonstrations
--------------

.. _demo-credentials-config:

FLEXMEASURES_PUBLIC_DEMO_CREDENTIALS
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

When ``FLEXMEASURES_MODE=demo``\ , this can hold login credentials (demo user email and password, e.g. ``("demo at seita.nl", "flexdemo")``\ ), so anyone can log in and try out the platform.

Default: ``None``

FLEXMEASURES_CREATE_TEMPLATE_ASSETS_ON_STARTUP
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Whether FlexMeasures should create its built-in starter template assets when the
application starts.

If ``True``, FlexMeasures provisions a small set of public starter templates,
such as ``Battery Template``, ``EV Charger Template`` and ``Heat Pump Template``,
if they do not exist yet. Together with the asset copy workflow, new users will
find FlexMeasures to be more useful out of the box.

If one of these built-in templates is deleted while this setting remains
``True``, FlexMeasures will recreate the missing template on the next
application startup.

If ``False``, no template assets are created automatically at startup.

Default: ``True``

.. _sunset-config:

API Deprecation and Sunset
--------------------------

FLEXMEASURES_DEPRECATION_AND_SUNSET
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Allow hosts to override the built-in deprecation and sunset metadata for API
versions.

Use one entry per API version. The supported keys are ``deprecation-date``, ``deprecation-link``, ``sunset-date`` and ``sunset-link``.
Dates may be strings of a format like ``"2026-08-01"``.

.. code-block:: python

    FLEXMEASURES_DEPRECATION_AND_SUNSET = {
        "api-v2.0": {
            "deprecation-date": "2026-08-01",
            "deprecation-link": "https://example.com/api/v2-deprecation",
            "sunset-date": "2026-11-01",
            "sunset-link": "https://example.com/api/v2-sunset",
        },
    }

The currently known API-version keys are:

* ``api-v1.0``
* ``api-v1.1``
* ``api-v1.2``
* ``api-v1.3``
* ``api-v2.0``

Default: ``{}`` (built-in metadata is used)

The built-in API-version deprecation metadata is defined in
``flexmeasures/api/sunset/__init__.py`` as ``SUNSET_INFO``. Hosts can use those
entries as the starting point for their own ``FLEXMEASURES_DEPRECATION_AND_SUNSET``
overrides.

.. note:: Deprecated fields are documented as legacy aliases and keep working silently until they can be removed in a future API version.


FLEXMEASURES_API_SUNSET_ACTIVE
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Allow control over the effect of sunsetting API versions.
Specifically, if True, the endpoints of sunset API versions will return ``HTTP status 410 (Gone)`` status codes.
If False, these endpoints will either return ``HTTP status 410 (Gone) status codes``, or work like before (including Deprecation and Sunset headers in their response), depending on whether the installed FlexMeasures version still contains the endpoint implementations.

Default: ``False``


.. _legacy-job-client-config:

FLEXMEASURES_LEGACY_JOB_RESPONSES_MAX_INCOMPATIBLE_CLIENT_VERSION
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Backwards-compatibility switch for job-related endpoints in API v3.

Mapping of version-valued asset attribute names to the maximum incompatible client version.
For each configured attribute, FlexMeasures checks the relevant asset itself, its parent asset, and its grandparent asset.
When empty, ingestion uses a connected ingestion worker when available, accepted trigger requests return ``202 Accepted``, and unfinished schedule requests return ``202 Accepted``.
As a compatibility exception, if an attribute contains its configured maximum version or a lower version, the client receives synchronous sensor-data ingestion, ``HTTP status 200 (OK)`` from accepted scheduling and forecasting triggers, and ``HTTP status 400`` while polling an unfinished schedule, with a message about the scheduling job "waiting to be processed".

For example:

.. code-block:: python

    FLEXMEASURES_LEGACY_JOB_RESPONSES_MAX_INCOMPATIBLE_CLIENT_VERSION = {
        "v2g-liberty-version": "0.9.1",
    }

Default: ``{}``


FLEXMEASURES_LEGACY_JOB_RESPONSES_ASSUME_THIS_CLIENT_VERSION
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

QA-only override that makes job-related endpoints use the legacy behaviour for
an assumed client version. This setting has the same mapping format as
``FLEXMEASURES_LEGACY_JOB_RESPONSES_MAX_INCOMPATIBLE_CLIENT_VERSION``: keys are
asset attribute names and values are client versions. FlexMeasures only compares
an assumed version with a maximum incompatible version under the same key. An
actual version found on the relevant asset hierarchy takes precedence over the
assumed version.

This is intended for automated backward-compatibility testing when the test
client creates its assets itself; production deployments should use the
asset-based setting above instead. For example, to test client version 0.8.1
against the maximum version from the example above:

.. code-block:: python

    FLEXMEASURES_LEGACY_JOB_RESPONSES_ASSUME_THIS_CLIENT_VERSION = {
        "v2g-liberty-version": "0.8.1",
    }

Default: ``{}``


.. _reporters-config:

Reporters
---------

FLEXMEASURES_REPORTER_VALIDATION_SKIP_METHODS
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Type: list of strings or comma-separated string

Defines the set of transformation methods in Pandas Reporters that should **skip signature validation**. These are typically “pseudo-methods” that are not native methods of Pandas or BeliefsDataFrame, but are still allowed in reporter transformations. Arguments for these methods are validated with custom rules rather than against Python method signatures.

Extend this list if you want to permit additional pseudo-methods in reporter pipelines.

.. note::  Only add trusted pseudo-methods here. Since these methods bypass Python signature validation, loosening this list unnecessarily can reduce safety guarantees in your data processing pipeline.

.. note::  Names in this list also bypass the list of Pandas methods a transformation may use, along with any check of their arguments.
           For instance, adding ``pipe`` here lets reporter configs (which users can send through the API) call it with any function name.
           Methods that call other methods by name (``apply``, ``agg``, ``aggregate`` and ``transform``) are allowed without being listed here, as long as every name in their first argument is a method a transformation may use.

Default: ``["get_attribute"]``


Development
-----------

FLEXMEASURES_PROFILE_REQUESTS
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

If True, the processing time of requests are profiled.

The overall time used by requests are logged to the console. In addition, if `pyinstrument` is installed, then a profiling report is made (of time being spent in different function calls) for all Flask API endpoints.

The profiling results are stored in the ``profile_reports`` folder in the instance directory.

Note: Profile reports for API endpoints are overwritten on repetition of the same request.

Interesting for developers.

Default: ``False``


FLEXMEASURES_PROFILER_CONFIG
^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Keyword arguments passed to the profiler, such as the sampling interval (in seconds) for profiling the processing time of requests.

Interesting for developers.

Default:

.. code-block:: python

   dict(
       async_mode="disabled",
       interval=0.01,  # 10 ms sampling interval, enables coarse timer
       use_timing_thread=True,
   )


Old settings
------------

These settings are still accepted as fallbacks for backward compatibility, but
new host configuration should use the replacement settings mentioned below.

.. _sentry_access_token:

SENTRY_SDN
^^^^^^^^^^

Deprecated misspelling of ``SENTRY_DSN``. Only the environment variable is still
accepted as a fallback; config files should use ``SENTRY_DSN``.

Default: ``None``

FLEXMEASURES_MONITORING_MAIL_RECIPIENTS
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

.. deprecated:: 0.33

    Use ``FLEXMEASURES_DEFAULT_MONITORING_MAIL_RECIPIENTS`` instead.

Default: ``[]``

FLEXMEASURES_API_SUNSET_DATE
^^^^^^^^^^^^^^^^^^^^^^^^^^^^

.. deprecated:: 1.0.0

    Use ``FLEXMEASURES_DEPRECATION_AND_SUNSET`` instead.

Overrides the default sunset date across all sunset API versions if
``FLEXMEASURES_DEPRECATION_AND_SUNSET`` does not define a ``sunset-date`` for the
API version.

Default: ``None``

FLEXMEASURES_API_SUNSET_LINK
^^^^^^^^^^^^^^^^^^^^^^^^^^^^

.. deprecated:: 1.0.0

    Use ``FLEXMEASURES_DEPRECATION_AND_SUNSET`` instead.

Overrides the default sunset link across all sunset API versions if
``FLEXMEASURES_DEPRECATION_AND_SUNSET`` does not define a ``sunset-link`` for the
API version.

Default: ``None``

FLEXMEASURES_API_RATE_LIMIT_KEY
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

.. deprecated:: 1.1.0

    Triggers are always counted per account now, so this setting is ignored.
    FlexMeasures logs a warning at startup if it is set to anything other than ``"account"``.
    To give accounts more room, raise ``FLEXMEASURES_API_TRIGGER_RATE_LIMIT``, or the trigger rate limit of their plan.

It used to choose what ``FLEXMEASURES_API_TRIGGER_RATE_LIMIT`` was counted against: ``"account"``, ``"account+asset"`` or ``"user"``.

Default: ``"account"``
