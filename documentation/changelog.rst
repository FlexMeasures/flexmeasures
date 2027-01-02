
**********************
FlexMeasures Changelog
**********************


v1.3.0 | January xx, 2027
============================

.. warning:: Upgrading to this version requires running ``flexmeasures db upgrade`` (you can create a backup first with ``flexmeasures db-ops dump``).
             The migration lets a user have a data source for each type of data they record, such as a forecaster source next to their user source.

.. warning:: Sensors with a resolution of whole days now follow the calendar of their timezone everywhere, so on a day with a clock change, an event lasts 23 or 25 hours.
             This includes sensors that were created with ``PT24H``, as those were stored in the same way. To record per 24 hours instead, set the resolution of the sensor to ``PT24H`` again.
             Plugins should read the resolution of a daily sensor as ``timely_beliefs.NominalDuration(days=1)``, which is not equal to ``timedelta(days=1)``.

.. warning:: Forecasts now hold each reading of a regressor with a coarser resolution, such as hourly weather for a 15-minute solar forecast, where they used to interpolate between readings.
             If you use the `weather plugin <https://github.com/FlexMeasures/flexmeasures-weather>`_, upgrade it as well, and run ``flexmeasures weather update-sensors`` once: it updates your existing weather sensors, so that forecasts keep interpolating the weather.
             For other regressors that change gradually, see :ref:`forecasting_regressors`.

New features
-------------
* ``flexmeasures monitor automations`` also reports the automations whose runs were not dispatched for more than 15 minutes (the new ``FLEXMEASURES_MONITOR_AUTOMATIONS_NOT_DISPATCHED_AFTER`` setting), which tells the host that ``flexmeasures jobs run-automations`` is not running, once per outage, and counts a run as failed when no worker started any of its jobs within 30 minutes (the new ``FLEXMEASURES_MONITOR_AUTOMATIONS_NOT_STARTED_AFTER`` setting), naming the queues its jobs wait in [see `PR #3088 <https://www.github.com/FlexMeasures/flexmeasures/pull/3088>`_]
* Data posted to a sensor through the API can say it is a forecast (``"source-type": "forecaster"``), so that a client can record its measurements and its own forecasts on one sensor and read them apart by source type; such data is recorded under a forecaster source of the posting user, which keeps it traceable to who posted it [see `PR #3083 <https://www.github.com/FlexMeasures/flexmeasures/pull/3083>`_]
* Admins can manage the connector daemons a host lists in ``FLEXMEASURES_CONNECTORS``, such as an S2 Connect CEM, from a **Connectors** page in the UI: each connector's health and paired devices, a one-time pairing code with its QR code and the certificate fingerprint to compare on the device, pairing a device which waits for the connector by typing its code, and unpairing a device while its asset is kept; a daemon with a self-signed certificate is trusted by pinning its fingerprint (``tls_fingerprint``), and plain HTTP is only allowed per connector (``allow_http``) [see `PR #3029 <https://www.github.com/FlexMeasures/flexmeasures/pull/3029>`_]
* A schedule whose devices react to deviations first refreshes the near term of the forecasts of the site's inflexible devices with the latest measurements, holding the measured level and fading it into the forecast on record within the hour, whatever recorded that forecast, on the sensors of the site's own organisation, so that a schedule triggered again starts from where the site is [see `PR #2960 <https://www.github.com/FlexMeasures/flexmeasures/pull/2960>`_]
* The asset, sensor and organisation pages show the details a connector (or plugin) keeps under a namespace of its own, such as ``s2``, as a table of their own, for each namespace listed in the new ``FLEXMEASURES_ATTRIBUTE_NAMESPACES`` setting (by default ``s2``, ``ocpp``, ``matter``, ``eebus`` and ``modbus``) or in a plugin's ``__attribute_namespaces__``, and show lists and other mappings as JSON [see `PR #3048 <https://www.github.com/FlexMeasures/flexmeasures/pull/3048>`_ and `PR #3076 <https://www.github.com/FlexMeasures/flexmeasures/pull/3076>`_]
* Clients can update an asset or sensor without overwriting what another client changed meanwhile: ``GET`` and ``PATCH`` on an asset or sensor send an ``ETag``, and ``PATCH`` with that ETag in ``If-Match`` is refused with ``412`` if the asset or sensor changed since (the new setting ``CORS_EXPOSE_HEADERS`` lets JavaScript on allowed cross-origins read that ETag); with ``?namespace=s2``, ``GET`` and ``PATCH`` work on one namespace of the attributes only, with an ETag of its own, so clients that each keep to their own namespace do not get in each other's way; each change to an asset's or sensor's attributes is audited per namespace (top-level key, such as ``attributes.s2``), with its old and new value [see `PR #3053 <https://www.github.com/FlexMeasures/flexmeasures/pull/3053>`_]
* The listings of organisations, assets and users share a modern look, with the main button in the same place on each (the user listing now offers "Create user"), a search box next to the filters, avatars, asset type icons, roles in plain words and an ID column, and they sort correctly: organisations by their own number of assets or users, users by ID, and users who never logged in after those who did; every other table in the UI, such as those of an organisation's users and assets, an asset's sensors and child assets, audit logs and jobs, has the same look; login and audit log times show in the right timezone, hovering over a user no longer says "View this asset", and the UI says "organisation" for organisations (the menu says "Organisations", or a member's own organisation by name) [see `PR #3028 <https://www.github.com/FlexMeasures/flexmeasures/pull/3028>`_]
* A job of an automation that failed because of the platform is always retried before the automation's next run is due, also with ``max-job-retries`` set to 0 (the default): once if its worker disappeared, and up to twice if it lost its connection to the database or Redis or ran into a deadlock; ``max-job-retries`` keeps deciding about all other failures, and a plugin's automation type is only retried if the plugin declares that safe [see `PR #3150 <https://www.github.com/FlexMeasures/flexmeasures/pull/3150>`_]
* A ``PandasReporter`` can save a report computed from forecasts as a forecast, so that it is not taken for firm data (for instance by a forecaster training on it): with ``"derive-source-type": true`` in its parameters, a report that read forecasts is saved under a ``forecaster``-type source, and otherwise one that read schedules under a ``scheduler``-type source, and an output can name a boolean frame in ``source-type-from`` to save only the events it marks (such as tariffs without a known price) as forecasts (such a report cannot have a ``belief-horizon``); ``derive-source-type`` is off by default in v1.3 and will be on by default from v1.4, so set it to ``false`` to keep a report under its ``reporter``-type source [see `PR #3089 <https://www.github.com/FlexMeasures/flexmeasures/pull/3089>`_]
* Each of a device's ``operation-modes`` can have its own ``charging-efficiency`` and ``discharging-efficiency``, for devices that convert differently per mode, such as a heat pump with a backup heater or a battery that is less efficient at low power; a mode without one uses the device's own, and the reaction rules of a device that sets ``react`` count with what each mode yields [see `PR #3101 <https://www.github.com/FlexMeasures/flexmeasures/pull/3101>`_, `PR #3105 <https://www.github.com/FlexMeasures/flexmeasures/pull/3105>`_ and `PR #3113 <https://www.github.com/FlexMeasures/flexmeasures/pull/3113>`_]
* The UI has a dark theme: choose between light (the default), dark or auto (which follows the device's setting) in the navigation bar; charts, maps and the API documentation follow along, exported chart images stay light, and an organisation's own colours are kept, lightened where text in them would be hard to read [see `PR #3102 <https://www.github.com/FlexMeasures/flexmeasures/pull/3102>`_]
* Each asset has a **Connectors** page, where admins of its organisation pair and unpair devices, and everyone who may read the asset sees which devices are paired and connected; the host couples a connector to an asset with ``asset`` in ``FLEXMEASURES_CONNECTORS`` [see `PR #3100 <https://www.github.com/FlexMeasures/flexmeasures/pull/3100>`_]
* Admins of an organisation can add a connector on the **Connectors** page of an asset themselves, once the host sets ``FLEXMEASURES_CONNECTOR_LINK_ORIGIN``: the connector pairs with FlexMeasures by a one-time installation code and then checks in every few seconds, so it needs neither an entry in ``FLEXMEASURES_CONNECTORS`` nor an open port behind a home router [see `PR #3104 <https://www.github.com/FlexMeasures/flexmeasures/pull/3104>`_ and `PR #3169 <https://www.github.com/FlexMeasures/flexmeasures/pull/3169>`_]
* Devices which a connector finds by itself, such as a charger which connects to it, wait for approval on the **Connectors** page of its asset: an admin of the organisation approves a device, which then gets an asset with the sensors its connector proposed, or rejects it, and can also let a connector add its devices without asking [see `PR #3114 <https://www.github.com/FlexMeasures/flexmeasures/pull/3114>`_]
* The scheduler values the energy left in storage at the end of a schedule, so it no longer sells or uses it all just because the schedule ends, and it charges in time for a state of charge that is needed shortly after the schedule; it works this value out by itself from the known prices and the rest of the flex-config, also for storage shared by several devices and for heat buffers, and the API returns with a schedule what a kWh is worth in each range of fill levels [see `PR #2310 <https://www.github.com/FlexMeasures/flexmeasures/pull/2310>`_ and `PR #3108 <https://www.github.com/FlexMeasures/flexmeasures/pull/3108>`_]
* A device in the flex-model can belong to several groups, with a share of its power in each (such as ``{"asset": 7, "share": "1/3"}``), so that a three-phase battery or charger is scheduled as one device next to single-phase ones while each phase of the connection stays within its own limit; the shares also count in the groups' schedules, in commitments and reports over a group, and in the groups served to devices that react to deviations, and the flex-model editor in the UI can set them [see `PR #3103 <https://www.github.com/FlexMeasures/flexmeasures/pull/3103>`_]
* Sensors can record per calendar day, week, month or year (such as ``P1D`` or ``P1M``) or per fixed amount of time (such as ``PT24H``), and FlexMeasures keeps these apart: when posting, resampling, converting between energy and power, reporting or deleting, the day of a clock change counts its 23 or 25 hours, where a day was sometimes read as 24 hours, and draft values for a daily sensor can be saved across a clock change; the *New sensor* form accepts them, too, lets you set the timezone of the sensor, and says which field is wrong and why when a new sensor or an edit is refused; there and where you edit a sensor, the timezone field explains that days, months and years start at midnight in that timezone, which can no longer be changed once a sensor that records per day, month or year has data [see `PR #3125 <https://www.github.com/FlexMeasures/flexmeasures/pull/3125>`_]
* Forecasts can smooth a regressor with a coarser resolution, such as the hourly average wind speed for a 15-minute wind power forecast, rather than hold each reading: set the sensor attribute ``interpolate`` to ``monotone`` for a curve that preserves the averages [see `PR #3119 <https://www.github.com/FlexMeasures/flexmeasures/pull/3119>`_]
* Sensors whose values stand for an instant (``cell-method: point``) need a resolution of zero, so that the time of each value is clear: new sensors with another resolution are refused, and so are changes to that effect, while existing ones keep working [see `PR #3144 <https://www.github.com/FlexMeasures/flexmeasures/pull/3144>`_]
* The dashboard counts assets per type or organisation in tiles, and hovering over a tile shows only its assets on the map [see `PR #3141 <https://www.github.com/FlexMeasures/flexmeasures/pull/3141>`_]
* The forecaster config's ``model`` field now chooses the model to forecast with, and plugins can add their own models with ``register_model``, including models that read gaps in the data themselves, such as pretrained time-series models; a config that names a model that is not registered, which used to be ignored, is now refused [see `PR #3092 <https://www.github.com/FlexMeasures/flexmeasures/pull/3092>`_]

Infrastructure / Support
-------------------------
* FlexMeasures declares every package it imports directly (alembic, Jinja2, jsonschema, libpass, MarkupSafe, numpy, python-dateutil and WTForms were missing), rather than rely on other packages to bring them along, and CI checks this for new imports [see `PR #3174 <https://www.github.com/FlexMeasures/flexmeasures/pull/3174>`_]
* Every week, CI installs the latest release of each supported release line (1.0.x and newer) from PyPI, as ``pip install flexmeasures`` does, and starts the app, also as a production server with Sentry, and opens an issue for a line that no longer works because of a new release of a dependency, so that it gets a patch release soon [see `PR #3175 <https://www.github.com/FlexMeasures/flexmeasures/pull/3175>`_]
* Speed up the paths that look up all assets below an asset (such as the *Automations* page and automations listing of an asset with its child assets, checking the sensors of a schedule trigger, and deleting an asset), by fetching the whole asset tree with one database query instead of one query per asset in it [see `PR #3080 <https://www.github.com/FlexMeasures/flexmeasures/pull/3080>`_]
* The documentation on commitments explains the sign of the deviation prices (a negative ``down-price`` penalises falling short of the baseline), with an example that rewards charging on own solar power [see `PR #3121 <https://www.github.com/FlexMeasures/flexmeasures/pull/3121>`_]
* Five API tests that passed only after an earlier test had created the user they log in as now set up that user themselves, so each of them also passes when run on its own [see `PR #3079 <https://www.github.com/FlexMeasures/flexmeasures/pull/3079>`_]
* A pre-commit hook (also run in CI) catches database migrations with more than one head, such as after merging two branches that each added a migration, and names the ``flexmeasures db merge`` command that joins them [see `PR #3078 <https://www.github.com/FlexMeasures/flexmeasures/pull/3078>`_]
* CI upgrades a database that earlier releases filled with data, and checks that the data is unchanged and that FlexMeasures keeps computing with it, so that a migration that only works on an empty database is noticed before it is released [see `PR #3117 <https://www.github.com/FlexMeasures/flexmeasures/pull/3117>`_]
* After each stable release, CI checks that a plugin newly generated from ``flexmeasures-plugin-template`` still works with it [see `PR #3176 <https://www.github.com/FlexMeasures/flexmeasures/pull/3176>`_]
* Speed up the jobs table on an asset's status page, which now reads the job indexes of the asset, its child assets and all their sensors in a fixed number of Redis round trips, rather than three per asset or sensor and queue; for a site with 10 child assets of 5 sensors each, a page now loads in ~30 ms instead of ~1 s when a Redis round trip takes 1 ms [see `PR #3081 <https://www.github.com/FlexMeasures/flexmeasures/pull/3081>`_]
* Hosts whose database server provides TimescaleDB can store time series data in a compressed hypertable, which takes far less disk space, using the new ``flexmeasures db-ops enable-timescaledb`` command (and go back with ``flexmeasures db-ops disable-timescaledb``) [see `PR #2909 <https://www.github.com/FlexMeasures/flexmeasures/pull/2909>`_]
* Plugins that import data of an outside party, such as a market or weather service, can name that party's organisation (by overwriting ``get_provider_account`` in their data generator), so that the data their automations record on public assets can be filtered by organisation with ``source-account`` [see `PR #3094 <https://www.github.com/FlexMeasures/flexmeasures/pull/3094>`_]
* The Charge Points chart draws, zooms and filters much faster when it shows many charging sessions, and the data of asset charts with many sensors loads faster [see `PR #3140 <https://www.github.com/FlexMeasures/flexmeasures/pull/3140>`_]
* Load data much faster when it is shown or fetched in another resolution than it is recorded in and comes from several sources (30,000 values in about a quarter of a second, rather than 40 seconds), also per calendar day, thanks to timely-beliefs 6.1.0, and stop such data from taking up ever more memory on asset charts; summing sensors, fetching sensor data, saving forecasts and scheduling with a solver other than the default one are faster, too [see `PR #3145 <https://www.github.com/FlexMeasures/flexmeasures/pull/3145>`_ and `PR #3153 <https://www.github.com/FlexMeasures/flexmeasures/pull/3153>`_]

* Upgrade the locked dependencies (which the Docker image installs), notably sentry-sdk to 3, python-dateutil to 4, croniter to 8, flask-security-too to 5.9.4 and highspy to 1.16; logged errors keep reaching Sentry as events and refresh-token retries within the grace period keep returning the same replacement token, as before, while descriptions in the OpenAPI spec now use Markdown instead of HTML markup, and the solver tests accept the behaviour of both HiGHS 1.15 and 1.16, so they also pass against an older highspy than the lock installs [see `PR #3043 <https://www.github.com/FlexMeasures/flexmeasures/pull/3043>`_]
* A connection that drops, or a server that is down or busy, for a moment while fetching the UI's third-party libraries no longer fails the build of the Docker image or the fetch command: each download is tried again up to three times [see `PR #3133 <https://www.github.com/FlexMeasures/flexmeasures/pull/3133>`_]

Bugfixes
-----------
* A ``PandasReporter`` converting power to energy (e.g. kW to kWh) for an input sensor whose resolution differs from the report's now uses the report's resolution, rather than reporting too little or too much energy [see `PR #2876 <https://www.github.com/FlexMeasures/flexmeasures/pull/2876>`_]
* After saving attributes in the attributes editor, the asset, sensor and organisation pages reload, so they show the saved attributes rather than the ones from before [see `PR #3048 <https://www.github.com/FlexMeasures/flexmeasures/pull/3048>`_]
* An organisation page lists its own client organisations again, rather than also their clients [see `PR #3071 <https://www.github.com/FlexMeasures/flexmeasures/pull/3071>`_]
* A schedule indexed in a region's timezone (as the process scheduler returns for a start in one, and custom schedulers may) is recorded with the belief time it was given for all of its values, also across a daylight saving time change, where part of them used to get a belief time an hour off [see `PR #3077 <https://www.github.com/FlexMeasures/flexmeasures/pull/3077>`_]
* The toy tutorial's setup on your own PC gives its database user the rights to create tables (needed from PostgreSQL 15 on), as does the database setup in the hosting docs, and the toy tutorial and the quickstart quote ``SECURITY_TOTP_SECRETS`` for the shell [see `PR #3075 <https://www.github.com/FlexMeasures/flexmeasures/pull/3075>`_]
* The API refuses attributes of an asset, sensor or organisation that are not a JSON object (such as a list) with a message saying so, rather than failing with a server error [see `PR #3072 <https://www.github.com/FlexMeasures/flexmeasures/pull/3072>`_]
* Forecasts made before their inputs are complete, such as day-ahead price forecasts made before the auction, start from the last known value rather than from a made-up stretch of that value held flat, and probabilistic forecasts work again, with each value labelled with its own quantile [see `PR #3091 <https://www.github.com/FlexMeasures/flexmeasures/pull/3091>`_]
* Forecasting from several moments in one run, as when backtesting, no longer fails when the model is retrained in between, covers the whole period, and leaves out events after its end; periods shorter than an hour and sensors with a resolution of more than an hour can be forecast, too [see `PR #3154 <https://www.github.com/FlexMeasures/flexmeasures/pull/3154>`_]
* Backtesting forecasts over several days with a ``prior`` uses, for each forecast, the data recorded before its own belief time, rather than only the data recorded before the first one, which made the later forecasts look much worse than they would have been [see `PR #3159 <https://www.github.com/FlexMeasures/flexmeasures/pull/3159>`_]
* Posting sensor data with an empty or missing list of values, or with a request body that is not a JSON object, is refused with a message on what to send, rather than failing with a server error [see `PR #3073 <https://www.github.com/FlexMeasures/flexmeasures/pull/3073>`_]
* A scheduler started from Python code, such as a plugin, with a start, end or belief time in a region's timezone (as a plain ``datetime`` with a ``zoneinfo`` or ``dateutil`` timezone) no longer looks for a state-of-charge reading in a window that is an hour off, nor refuses a valid period, around a daylight saving time change [see `PR #3173 <https://www.github.com/FlexMeasures/flexmeasures/pull/3173>`_]
* Uploading a file with sensor data that cannot be read, such as one with text instead of a number, is refused with a message that names the file and says what is wrong with it, rather than failing with a server error [see `PR #3122 <https://www.github.com/FlexMeasures/flexmeasures/pull/3122>`_]
* On asset and user pages, users whose menu has no *Assets* or *Users* item, such as users without admin rights, see *My Account* highlighted, as they reach those pages through it [see `PR #3025 <https://www.github.com/FlexMeasures/flexmeasures/pull/3025>`_]
* The audit log no longer says a change to an organisation or an automation was made "via API" when it may have been made in the UI, which makes its changes through the API, too; it now says "via the API or UI" [see `PR #3024 <https://www.github.com/FlexMeasures/flexmeasures/pull/3024>`_]
* A report with ``check-output-resolution: false`` records its results at the belief time they were computed for, rather than one output interval later (such as 15 minutes for the ``regularise`` template on a 15-minute sensor), and each flow from the ``meter-readings-to-flow`` template is believed after the reading that closes its interval, rather than at its opening reading; a report made from that template before this version needs ``droplevels: true`` added to its config for this, or its flows on a sensor with a resolution are believed one interval too early [see `PR #3085 <https://www.github.com/FlexMeasures/flexmeasures/pull/3085>`_]
* Forecasts use a regressor with a coarser resolution than the sensor being forecast as it was recorded, with each reading holding for the whole time it covers (such as a daily value for every quarter-hour of its day), rather than sliding from one reading to the next; this also changes 15-minute forecasts that use hourly weather sensors, unless those have a resolution of zero, whose readings are still interpolated [see `PR #3096 <https://www.github.com/FlexMeasures/flexmeasures/pull/3096>`_]
* After saving the graphs of an asset, limits shown from a flex-context or flex-model stay in the graph they were added to, rather than moving to a graph of their own until the page is reloaded [see `PR #3093 <https://www.github.com/FlexMeasures/flexmeasures/pull/3093>`_]
* When the operating system of the server is set to another timezone than UTC, hovering over the last login of a user shows the right time in ``FLEXMEASURES_TIMEZONE``, and ``flexmeasures show account`` tells correctly how long ago users logged in, where both used to be off by the difference; hovering over *never* no longer shows the current time [see `PR #3107 <https://www.github.com/FlexMeasures/flexmeasures/pull/3107>`_ and `PR #3112 <https://www.github.com/FlexMeasures/flexmeasures/pull/3112>`_]
* ``flexmeasures delete beliefs`` says which data sources and period it deletes beliefs of, rather than suggesting that a sensor lost all its data, and with ``--end`` it keeps the events still going on at that time, some of which it used to delete without counting them [see `PR #3124 <https://www.github.com/FlexMeasures/flexmeasures/pull/3124>`_]
* ``flexmeasures delete beliefs --asset`` deletes the beliefs of child assets only if ``--offspring`` is given, where it used to delete them anyway [see `PR #3124 <https://www.github.com/FlexMeasures/flexmeasures/pull/3124>`_]
* The reaction rules of a device in a group with a capacity, such as a battery behind a feeder, no longer count on making up for energy at times when the group is already at its capacity, which made such a device save energy it could not use later (or give away energy it could not get back), and could leave a jump out of its curve [see `PR #3128 <https://www.github.com/FlexMeasures/flexmeasures/pull/3128>`_]
* Copying a site whose groups are given by asset (``"group": {"asset": 7}``) points the copied devices and commitments at the copied groups, rather than at those of the original site, so that the copy can be scheduled; a device copied within its site stays in its groups, and otherwise groups on private assets outside the copy are left out [see `PR #3126 <https://www.github.com/FlexMeasures/flexmeasures/pull/3126>`_]
* The curve that tells a device how to react to deviations no longer goes wrong where several setpoints cost the same: rounding errors could make it bend away from all of them, so that a battery charged less than planned while there was power to spare, or went past a limit with a breach price [see `PR #3132 <https://www.github.com/FlexMeasures/flexmeasures/pull/3132>`_]
* The graphs of a copied site show the limits from the flex-context and flex-model of the copy, rather than those of the original site, and still show them when the site is copied to another organisation; limits of private assets outside the copy are left out, unless the copy is placed in the site they belong to [see `PR #3131 <https://www.github.com/FlexMeasures/flexmeasures/pull/3131>`_]
* ``flexmeasures edit transfer-parenthood`` refuses to give an asset itself or one of its descendants as its parent, instead of running forever [see `PR #3127 <https://www.github.com/FlexMeasures/flexmeasures/pull/3127>`_]
* The scheduler leaves out a flex-model entry that names no sensor to record a schedule on, such as a phase of the connection with no devices on it, or an asset with only a stored ``power-capacity``, and logs a warning; it used to plan such an entry as a battery without limits on its stored energy, and the other devices around it, so schedules may change for sites that have such entries; the docs also explain how to leave out a device that is away (see :ref:`absent_devices`) [see `PR #3143 <https://www.github.com/FlexMeasures/flexmeasures/pull/3143>`_]
* A schedule triggered on a sensor is recorded on that sensor also if an asset below the sensor's asset has a stored flex-model, where the sensor used to get no schedule [see `PR #3160 <https://www.github.com/FlexMeasures/flexmeasures/pull/3160>`_]
* Posting data with nulls, or uploading a file with empty cells, at a finer resolution than that of a sensor that records amounts (``cell-method: sum``), such as quarter-hourly readings of an hourly meter, no longer records 0 for an hour without any value, but nothing; uploading a file without any rows for such an hour no longer fails [see `PR #3146 <https://www.github.com/FlexMeasures/flexmeasures/pull/3146>`_]
* ``flexmeasures edit resample-data`` follows the sensor attribute ``cell-method``, so that the energy recorded by a meter (``sum``) is split or summed and keeps its total, rather than being repeated or averaged [see `PR #3136 <https://www.github.com/FlexMeasures/flexmeasures/pull/3136>`_]
* ``flexmeasures edit resample-data`` with ``--from`` or ``--until`` replaces all original data in that window, rather than keeping some of it next to the resampled data: the original event that ``--from`` falls in and, when downsampling, the original events in the last step of the window [see `PR #2927 <https://www.github.com/FlexMeasures/flexmeasures/pull/2927>`_]
* ``flexmeasures edit resample-data`` refuses to go to a coarser resolution if ``--from`` or ``--until`` falls within a new event, such as halfway an hour, and names the nearest times that fit, rather than recording an event based on part of its data; it also refuses a window in which no whole number of new events fits, such as weeks in 10 days, and keeps what older versions of a data source recorded, which it used to delete [see `PR #3153 <https://www.github.com/FlexMeasures/flexmeasures/pull/3153>`_]
* Forecasts no longer fail for hourly sensors in a timezone that is not a whole number of hours from UTC (such as Adelaide's) when the data they learn from includes the hour that occurs twice, and a pre-commit hook (also run in CI) catches time code that fails when the clocks change or depends on the timezone of the server's operating system [see `PR #3156 <https://www.github.com/FlexMeasures/flexmeasures/pull/3156>`_]
* Creating a sensor, or triggering a schedule or forecasts, with a request body that is not a JSON object, and uploading sensor data without a file, is refused with a message on what is wrong, rather than failing with a server error; a test now sends malformed request bodies to every API endpoint, so that new endpoints are covered, too; deleting the data or annotations of a sensor through the API with filters that cannot be read (such as broken JSON, or JSON sent without its content type) is refused, too, rather than deleting everything [see `PR #3162 <https://www.github.com/FlexMeasures/flexmeasures/pull/3162>`_]
* Revoking a connector while it checks in no longer tells the connector that its user was deactivated rather than that it was revoked [see `PR #3138 <https://www.github.com/FlexMeasures/flexmeasures/pull/3138>`_]
* ``flexmeasures roles add`` and ``flexmeasures roles remove`` also work for inactive users, where adding a role used to report success without adding it [see `PR #3166 <https://www.github.com/FlexMeasures/flexmeasures/pull/3166>`_]
* The audit log also records changes to a user that a host makes with the CLI: activating or deactivating the user, adding or removing a role, and resetting the user's access; password changes and resets now also show up in the audit log of the user's organisation [see `PR #3167 <https://www.github.com/FlexMeasures/flexmeasures/pull/3167>`_]


v1.2.2 | December 29, 2026
============================

Infrastructure / Support
-------------------------
* Schedules with reaction rules no longer serve the undocumented ``react`` and ``band`` of the v1.2.0 release candidates: each reaction object holds the ``reference`` and ``curve`` (and any ``groups``), from which clients can derive both [see `PR #3097 <https://www.github.com/FlexMeasures/flexmeasures/pull/3097>`_]
* FlexMeasures 1.2.2 requires timely-beliefs below 6, in which a resolution of 24 hours no longer means a calendar day, so that a fresh ``pip install flexmeasures`` keeps working once timely-beliefs 6 is released; support for it follows in a later minor version of FlexMeasures (see `timely-beliefs PR #291 <https://www.github.com/SeitaBV/timely-beliefs/pull/291>`_)

Bugfixes
-----------
* The UI's pop-up messages and the list of sensors on an asset's Properties page show what users typed or uploaded, such as the name of a sensor, the title of a graph or the contents of a file, as plain text, so it can no longer run a script in someone's browser. A plugin that shows a message with markup of its own now needs to pass ``{ html: true }`` to ``showToast``. Sensor units no longer go missing on the Context page and in the graph editor [see `GHSA-8jhg-vp9f-mqwh <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-8jhg-vp9f-mqwh>`_]
* Polling a job that waits for another one (such as each device's job in a sequential schedule, or a forecast over several cycles) tells the client what it waits for, rather than failing with a server error, and the job id returned for a sequential schedule serves each device's schedule [see `PR #3074 <https://www.github.com/FlexMeasures/flexmeasures/pull/3074>`_]
* A device with reaction rules that stayed off in the plan, because its least power (as set by its ``operation-modes``) did not fit within a site capacity, reacts once the load leaves room for it [see `PR #3113 <https://www.github.com/FlexMeasures/flexmeasures/pull/3113>`_]
* Around a daylight saving time change, a schedule can start from a state-of-charge reading in the hour that occurs twice, or just before the hour that is skipped, and a file with values in the hour that occurs twice can be uploaded, for sensors in a region's timezone; a file whose times have different UTC offsets, such as before and after the change, can be uploaded to any sensor; these used to fail with ``Cannot infer dst time``, ``nonexistent time`` or ``Mixed timezones detected`` [see `PR #3115 <https://www.github.com/FlexMeasures/flexmeasures/pull/3115>`_]


v1.1.6 | December 29, 2026
============================

Infrastructure / Support
-------------------------
* FlexMeasures 1.1.6 requires timely-beliefs below 6, in which a resolution of 24 hours no longer means a calendar day, so that a fresh ``pip install flexmeasures`` keeps working once timely-beliefs 6 is released; support for it follows in a later minor version of FlexMeasures (see `timely-beliefs PR #291 <https://www.github.com/SeitaBV/timely-beliefs/pull/291>`_)

Bugfixes
-----------
* The UI's pop-up messages and the list of sensors on an asset's Properties page show what users typed or uploaded, such as the name of a sensor, the title of a graph or the contents of a file, as plain text, so it can no longer run a script in someone's browser. A plugin that shows a message with markup of its own now needs to pass ``{ html: true }`` to ``showToast``. Sensor units no longer go missing on the Context page and in the graph editor [see `GHSA-8jhg-vp9f-mqwh <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-8jhg-vp9f-mqwh>`_]
* Polling a job that waits for another one (such as each device's job in a sequential schedule, or a forecast over several cycles) tells the client what it waits for, rather than failing with a server error, and the job id returned for a sequential schedule serves each device's schedule [see `PR #3074 <https://www.github.com/FlexMeasures/flexmeasures/pull/3074>`_]
* Around a daylight saving time change, a schedule can start from a state-of-charge reading in the hour that occurs twice, or just before the hour that is skipped, and a file with values in the hour that occurs twice can be uploaded, for sensors in a region's timezone; these used to fail with ``Cannot infer dst time`` or ``nonexistent time`` [see `PR #3115 <https://www.github.com/FlexMeasures/flexmeasures/pull/3115>`_]


v1.0.6 | December 29, 2026
============================

Infrastructure / Support
-------------------------
* FlexMeasures 1.0.6 requires timely-beliefs below 6, in which a resolution of 24 hours no longer means a calendar day, so that a fresh ``pip install flexmeasures`` keeps working once timely-beliefs 6 is released; support for it follows in a later minor version of FlexMeasures (see `timely-beliefs PR #291 <https://www.github.com/SeitaBV/timely-beliefs/pull/291>`_)

Bugfixes
-----------
* The UI's pop-up messages, lists of sensors, the asset and sensor pages and KPI cards show what users typed or uploaded, such as the name of a sensor, the title of a graph or the name of a file, as plain text, so it can no longer run a script in someone's browser. A plugin that shows a message with markup of its own now needs to pass ``{ html: true }`` to ``showToast``. Sensor units no longer go missing in the graph editor [see `GHSA-8jhg-vp9f-mqwh <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-8jhg-vp9f-mqwh>`_]
* Polling a job that waits for another one (such as each device's job in a sequential schedule, or a forecast over several cycles) tells the client what it waits for, rather than failing with a server error, and the job id returned for a sequential schedule serves each device's schedule [see `PR #3074 <https://www.github.com/FlexMeasures/flexmeasures/pull/3074>`_]
* Around a daylight saving time change, a schedule can start from a state-of-charge reading in the hour that occurs twice, or just before the hour that is skipped, and a file with values in the hour that occurs twice can be uploaded, for sensors in a region's timezone; these used to fail with ``Cannot infer dst time`` or ``nonexistent time`` [see `PR #3115 <https://www.github.com/FlexMeasures/flexmeasures/pull/3115>`_]


v1.2.1 | December 21, 2026
============================

Infrastructure / Support
-------------------------
* Before a release is published, and weekly, CI installs FlexMeasures without its lockfile, as ``pip install flexmeasures`` does, and creates the app, so that a dependency we use but do not declare is caught before users install a release that lacks it [see `PR #3061 <https://www.github.com/FlexMeasures/flexmeasures/pull/3061>`_]
* CI fetches the UI's third-party libraries before running the tests (cached between runs, and checked against their recorded SHA-256 hashes on every run), so the JavaScript tests that draw charts with ECharts run there instead of skipping themselves; one of them, which still left out the charge point chart names, is fixed [see `PR #3046 <https://www.github.com/FlexMeasures/flexmeasures/pull/3046>`_]
* The toy tutorials and their scripts all take tomorrow's date in Amsterdam, so the release QA workflow no longer fails when started in the hour or two before midnight UTC [see `PR #3039 <https://www.github.com/FlexMeasures/flexmeasures/pull/3039>`_]

Bugfixes
-----------
* Automation types that import data, such as those of plugins, get the ``"ingestion"`` values of ``FLEXMEASURES_AUTOMATION_DBLOGS_TTL`` and ``FLEXMEASURES_AUTOMATION_MIN_INTERVAL``, as these settings can name the queue an automation type's jobs go to; no type is called ``"ingestion"``, so those values held for no automation, and their runs were kept for 60 days rather than 14; likewise, plugin types whose jobs go to the scheduling or forecasting queue now get that queue's values (such as runs kept for 90 days, or at least an hour between runs) [see `PR #3068 <https://www.github.com/FlexMeasures/flexmeasures/pull/3068>`_]
* ``flexmeasures jobs stats`` reports the utilisation of the workers from the average load only, and shows the jobs queued right now apart from it, with an estimate of the time to clear them, so that a short burst of queued jobs no longer inflates the utilisation (to over 3000%, for instance) and the average waiting times [see `PR #3066 <https://www.github.com/FlexMeasures/flexmeasures/pull/3066>`_]
* A fresh ``pip install flexmeasures`` can start the app again: it failed with ``No module named 'six'``, which we used without declaring it, since python-dateutil 4 no longer brings it in [see `PR #3064 <https://www.github.com/FlexMeasures/flexmeasures/pull/3064>`_]
* With ``SENTRY_DSN`` set, FlexMeasures failed to start when pip installed sentry-sdk 3, which no longer accepts ``send_default_pii``; FlexMeasures 1.2.1 requires sentry-sdk below 3, and support for sentry-sdk 3 follows in v1.3.0 (see issue #3062 on GitHub)
* A device in a multi-device flex-model can give its ``state-of-charge`` as a time series, instead of crashing the scheduler [see `PR #3055 <https://www.github.com/FlexMeasures/flexmeasures/pull/3055>`_]
* Sensor charts show events that reach past the selected period, such as a monthly or yearly tariff viewed over a few days, rather than leaving them out [see `PR #3044 <https://www.github.com/FlexMeasures/flexmeasures/pull/3044>`_]


v1.1.5 | December 21, 2026
============================

Infrastructure / Support
-------------------------
* Before a release is published, and weekly, CI installs FlexMeasures without its lockfile, as ``pip install flexmeasures`` does, and creates the app, so that a dependency we use but do not declare is caught before users install a release that lacks it [see `PR #3061 <https://www.github.com/FlexMeasures/flexmeasures/pull/3061>`_]
* The toy tutorial scripts all take tomorrow's date in Amsterdam, so the release QA workflow no longer fails when started in the hour or two before midnight UTC [see `PR #3039 <https://www.github.com/FlexMeasures/flexmeasures/pull/3039>`_]

Bugfixes
-----------
* Automation types that import data, such as those of plugins, get the ``"ingestion"`` value of ``FLEXMEASURES_AUTOMATION_MIN_INTERVAL``, as this setting can name the queue an automation type's jobs go to; no type is called ``"ingestion"``, so that value held for no automation, and non-admins could not set them up to run more often than every 15 minutes rather than every minute; likewise, plugin types whose jobs go to the forecasting queue now get that queue's minimum interval of an hour [see `PR #3068 <https://www.github.com/FlexMeasures/flexmeasures/pull/3068>`_]
* A fresh ``pip install flexmeasures`` can start the app again: it failed with ``No module named 'six'``, which we used without declaring it, since python-dateutil 4 no longer brings it in [see `PR #3064 <https://www.github.com/FlexMeasures/flexmeasures/pull/3064>`_]
* With ``SENTRY_DSN`` set, FlexMeasures failed to start when pip installed sentry-sdk 3, which no longer accepts ``send_default_pii``; FlexMeasures 1.1.5 requires sentry-sdk below 3, and the 1.1.x line will not support sentry-sdk 3: for that, upgrade to v1.3.0 (see issue #3062 on GitHub)


v1.0.5 | December 21, 2026
============================

Infrastructure / Support
-------------------------
* Before a release is published, and weekly, CI installs FlexMeasures without its lockfile, as ``pip install flexmeasures`` does, and creates the app, so that a dependency we use but do not declare is caught before users install a release that lacks it [see `PR #3061 <https://www.github.com/FlexMeasures/flexmeasures/pull/3061>`_]

Bugfixes
-----------
* A fresh ``pip install flexmeasures`` can start the app again: it failed with ``No module named 'six'``, which we used without declaring it, since python-dateutil 4 no longer brings it in [see `PR #3064 <https://www.github.com/FlexMeasures/flexmeasures/pull/3064>`_]
* With ``SENTRY_DSN`` set, FlexMeasures failed to start when pip installed sentry-sdk 3, which no longer accepts ``send_default_pii``; FlexMeasures 1.0.5 requires sentry-sdk below 3, and the 1.0.x line will not support sentry-sdk 3: for that, upgrade to v1.3.0 (see issue #3062 on GitHub)
* On Python 3.11 and newer, a fresh ``pip install flexmeasures`` failed to start the app with ``'week' is an invalid keyword argument``, as Flask-Security-Too 5.9 cannot read our default ``SECURITY_TWO_FACTOR_LOGIN_VALIDITY`` of ``"1 week"``; FlexMeasures 1.0.5 requires Flask-Security-Too below 5.9, and v1.1.0 and later work with 5.9


v1.2.0 | December 18, 2026
============================

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/v120-easier-access-to-power-user-features/>`_.

.. warning:: Python 3.10 is no longer supported. Upgrade to Python 3.11 or newer (3.11 to 3.14 are supported) before upgrading FlexMeasures.

.. warning:: Upgrading to this version requires running ``flexmeasures db upgrade`` (you can create a backup first with ``flexmeasures db-ops dump``).
             Most migrations add tables and columns for new features: automation dependencies, critical and unmonitored automations, runs on demand, retry settings and run statuses, and API refresh tokens.
             A few change existing data:

             - The automation's ``schedule_revision`` is renamed to ``revision``.
             - Assets whose ``sensors_to_show`` was empty have it unset, so that their graphs are suggested again.
             - Each account admin is subscribed to the failed automation runs of their own organisation, and each consultant to those of all its client organisations, so they keep receiving the digest of ``flexmeasures monitor automations``.
             - The configs stored on the data sources of ``PandasReporter`` and ``ProfitOrLossReporter`` reports are respelled in kebab-case, so these reporters keep recording under the same data source.
               Where that makes two data sources identical (for instance, when a reporter already ran on the new code before the upgrade), they are merged as in the upgrade to v1.1: the one that recorded most recently keeps its ID, and the upgrade prints which data source was merged into which.
               Afterwards, ``flexmeasures jobs check-source-references`` lists report jobs still waiting in Redis that refer to a merged data source.
             - The runs of report automations, and of plugin automations whose plugin declares that safe, are now also queued again when queueing them failed, so the ones that failed before the upgrade have their attempts counted as used up, and are left as they are.

.. important:: **What to do**

   1. Run ``flexmeasures db upgrade``.
   2. Restart the workers together with the web processes, as workers running an earlier version refuse the report jobs this version queues (see *Upgrading* below).
   3. To email digests of failed automation runs, run ``flexmeasures monitor automations`` from cron, and set ``FLEXMEASURES_BASE_URL`` so that each automation links to its *Automations* page.
   4. If a plugin's reporter extends the config of the ``PandasReporter`` or ``ProfitOrLossReporter``, give the plugin a migration of its own (see *Plugins* below).

New features
-------------

**Automations**

* An automation can wait for the automations whose results it uses: each of its runs waits for their latest runs due at or before its own scheduled time, also on another schedule, and is skipped if one of them failed; set this up from the CLI (``--depends-on``), the API (``depends-on``) or the *Automations* page, which also draws the chain, and re-run a chain from an automation (``--with-downstream``) or up to it (``--with-upstream``) [see `PR #2706 <https://www.github.com/FlexMeasures/flexmeasures/pull/2706>`_ and `PR #3038 <https://www.github.com/FlexMeasures/flexmeasures/pull/3038>`_]
* An automation can retry its failed jobs before its next run is due (``max-job-retries`` and ``job-retry-delay``; for a plugin's automation type, if the plugin declares that safe with ``safe_to_retry=True``), and set how often and how far apart its runs are queued again (``max-dispatch-attempts`` and ``dispatch-retry-delay``; for a plugin's automation type, if the plugin declares that safe with ``safe_to_requeue=True``), from the CLI, the API and the *Automations* page; only the failed jobs and the jobs waiting for them run again, and a run waiting for a retry is not reported as failed until its retries run out [see `PR #2958 <https://www.github.com/FlexMeasures/flexmeasures/pull/2958>`_ and `PR #3033 <https://www.github.com/FlexMeasures/flexmeasures/pull/3033>`_]
* Hosts can email a digest of the automation runs that failed, got stuck or could not be queued, with ``flexmeasures monitor automations`` run from cron: each run is reported once, repeated failures are collapsed per automation, and with the new ``FLEXMEASURES_BASE_URL`` setting each automation links to its *Automations* page; users subscribe to an organisation's automations in a new *Notifications* dialogue on their user page, after which they receive a digest of the failed runs they may read and can do something about, such as when data is missing, saying in plain words what is wrong and what to do, and admins can switch an automation's monitoring off [see `PR #2671 <https://www.github.com/FlexMeasures/flexmeasures/pull/2671>`_, `PR #2702 <https://www.github.com/FlexMeasures/flexmeasures/pull/2702>`_, `PR #2703 <https://www.github.com/FlexMeasures/flexmeasures/pull/2703>`_, `PR #3001 <https://www.github.com/FlexMeasures/flexmeasures/pull/3001>`_ and `PR #3155 <https://www.github.com/FlexMeasures/flexmeasures/pull/3155>`_]
* Flag an automation as critical, and implement a hook that acts on its failed runs, such as paging the engineer on duty, from a plugin or by dotted path in the new ``FLEXMEASURES_CRITICAL_AUTOMATION_FAILURE_HOOKS`` setting [see `PR #2856 <https://www.github.com/FlexMeasures/flexmeasures/pull/2856>`_]
* See whether an automation's runs can start, or why they are refused (for instance, because the user it runs as was deactivated, or a sensor it reads was deleted), and whether its latest run's jobs failed, on the *Automations* page, in the API and in ``flexmeasures show automations``; existing automations get their status from the first ``flexmeasures jobs run-automations`` after upgrading [see `PR #2943 <https://www.github.com/FlexMeasures/flexmeasures/pull/2943>`_]
* An automation's parameters and data generator config can be edited after creation, from the CLI, the API and the UI; a new config moves the automation to the data source storing it, and the user the automation runs as is shown and can be taken over or handed to someone else [see `PR #2779 <https://www.github.com/FlexMeasures/flexmeasures/pull/2779>`_ and `PR #2942 <https://www.github.com/FlexMeasures/flexmeasures/pull/2942>`_]
* Bound the catch-up of missed automation runs with ``flexmeasures jobs run-automations --max-catchup <minutes>``, for instance when restarting a runner after an outage: older missed runs are recorded as skipped, except for critical automations, and each automation resumes on its next scheduled run [see `PR #2663 <https://www.github.com/FlexMeasures/flexmeasures/pull/2663>`_]
* The *New automation* form on an asset's *Automations* page also offers the automation types that installed plugins add, and the page only shows a tab for a plugin's automation type where the asset (or an included sub-asset) has an automation of that type, with a count on each tab [see `PR #2871 <https://www.github.com/FlexMeasures/flexmeasures/pull/2871>`_, `PR #2903 <https://www.github.com/FlexMeasures/flexmeasures/pull/2903>`_ and `PR #2937 <https://www.github.com/FlexMeasures/flexmeasures/pull/2937>`_]

**Reporting and forecasting**

* Define a report from one of nine prepared templates, such as energy costs, self-consumption, daily energy or a dynamic tariff, after filling in your own sensors: with ``flexmeasures add report --template`` or ``flexmeasures add automation --type reporting --template`` (list them with ``flexmeasures show report-templates``), or in the *New automation* form on an asset's *Automations* page, which offers only sensors in a fitting unit [see `PR #2300 <https://www.github.com/FlexMeasures/flexmeasures/pull/2300>`_, `PR #2945 <https://www.github.com/FlexMeasures/flexmeasures/pull/2945>`_ and `PR #2797 <https://www.github.com/FlexMeasures/flexmeasures/pull/2797>`_]
* A report's input and parameters, and the configs of the ``PandasReporter`` and ``ProfitOrLossReporter``, take their multiword fields in kebab-case, like the flex-config (such as ``source-types``, ``check-output-resolution`` and ``required-input``); an input calls its cut-off ``prior`` and its organisation filter ``source-account``, and the ``ProfitOrLossReporter`` takes its prices as ``consumption-price`` and ``production-price``, each a sensor reference that can filter the prices by source, as in the flex-context; the old spellings are still accepted, so existing reports, templates and automations keep working, while a field given in two spellings is refused [see `PR #2948 <https://www.github.com/FlexMeasures/flexmeasures/pull/2948>`_ and `PR #2985 <https://www.github.com/FlexMeasures/flexmeasures/pull/2985>`_]
* The ``AggregatorReporter`` saves a sum that includes a forecast as a forecast, under a ``forecaster``-type source (or one that includes a schedule as a schedule), so that, for instance, a forecast of a community's sum is not trained on the sum of its members' forecasts; a reporter can be set up again from such a source, and ``GET /api/v3_0/sources`` lists the sources of one data generator with its new ``data-generator`` filter [see `PR #2804 <https://www.github.com/FlexMeasures/flexmeasures/pull/2804>`_]

**Scheduling**

* Decide which devices give way when not all state-of-charge constraints can be met: name a ``priority`` in a device's flex-model, and set the ``soc-minima-breach-price`` and ``soc-maxima-breach-price`` for that priority in the flex-context's new ``priorities`` field (per commodity, in a multi-commodity flex-context), also in the UI's flex-context editor; for instance, an unavoidable charging shortfall then lands on one EV, rather than being spread over several [see `PR #2898 <https://www.github.com/FlexMeasures/flexmeasures/pull/2898>`_]
* Schedules can come with per-slot reaction rules that tell a device how to react locally to a deviation at the connection: the uncontrolled power the plan is balanced against, a curve of the device's setpoint per deviation that minimises the cost of every commitment the device moves (the price kink, site capacities and custom commitments), and the range each group of devices (a feeder, say) may deviate within; opt in per device with the new flex-model field ``react``. This feature is experimental: test it, but expect breaking changes [see `PR #2905 <https://www.github.com/FlexMeasures/flexmeasures/pull/2905>`_, `PR #2918 <https://www.github.com/FlexMeasures/flexmeasures/pull/2918>`_, `PR #2963 <https://www.github.com/FlexMeasures/flexmeasures/pull/2963>`_, `PR #2965 <https://www.github.com/FlexMeasures/flexmeasures/pull/2965>`_ and `PR #2986 <https://www.github.com/FlexMeasures/flexmeasures/pull/2986>`_]
* Run a schedule from an asset's context page, with checks for prices known at job time, temporary price and power-capacity choices, links to add missing power sensors, an option to create a sensor with repeating Dutch October or uniform demo prices, job progress, and an option to save the chosen defaults [see `PR #2713 <https://www.github.com/FlexMeasures/flexmeasures/pull/2713>`_]

**Sensor data**

* The sensor attribute ``cell-method``, which follows the `Climate and Forecast (CF) metadata conventions <https://cfconventions.org/Data/cf-conventions/cf-conventions-1.11/cf-conventions.html#cell-methods>`_, decides how data posted at another resolution is resampled, in any unit: ``sum`` (a change over the interval, such as kWh, m³, a ramp in kW or a price change) is split and summed, ``mean`` (a level, flow or price) is repeated and averaged, ``maximum`` and ``minimum`` are repeated and aggregated by maximum or minimum, and ``point`` (an instant) is repeated and its last value per interval kept; the attribute is validated on sensors, and a misspelt key such as ``cell_method`` is refused with a hint to use ``cell-method`` [see `PR #2929 <https://www.github.com/FlexMeasures/flexmeasures/pull/2929>`_]
* Repeat posted sensor data, such as a day of SoC limits, daily, on the same weekday, on workdays or on weekends, until a given date, with ``repeat`` and ``until`` on ``[POST] /sensors/(id)/data``, each repeat landing on the same local time, also across daylight saving time transitions (``dry-run`` shows what would be saved); on a sensor's page, the new *Draft values* panel lets you draft such values over the chart, preview them next to the existing data, and save them [see `PR #2707 <https://www.github.com/FlexMeasures/flexmeasures/pull/2707>`_, `PR #2709 <https://www.github.com/FlexMeasures/flexmeasures/pull/2709>`_, `PR #2710 <https://www.github.com/FlexMeasures/flexmeasures/pull/2710>`_ and `PR #2712 <https://www.github.com/FlexMeasures/flexmeasures/pull/2712>`_]
* ``search_beliefs`` (on sensors and assets), ``TimedBelief.search`` and the ``chart`` methods of sensors and assets accept ``events_occurring_after`` and ``events_occurring_before``, which select events that occur, at least in part, after or before the given time: that is how ``event_starts_after`` and ``event_ends_before`` have always been interpreted, despite what their names say, and the old names keep working [see `PR #2925 <https://www.github.com/FlexMeasures/flexmeasures/pull/2925>`_]

**UI and charts**

* Asset and sensor charts have public chart type names (``default`` and ``charge-point-sessions`` for assets; ``bar-chart``, ``histogram``, ``daily-heatmap`` and ``weekly-heatmap`` for sensors), which the chart endpoints document and check, while still accepting the names they took so far; an asset chart's data, also in its CSV export and when requested along with the chart from the API, holds only the sensors its chart type draws, and plugins can register their own chart types, which the asset and sensor pages offer where they apply [see `PR #2803 <https://www.github.com/FlexMeasures/flexmeasures/pull/2803>`_ and `PR #2805 <https://www.github.com/FlexMeasures/flexmeasures/pull/2805>`_]
* Replay data more smoothly on the asset graph and sensor pages: the ruler now moves continuously at a steady speed, the graphs update as soon as new data becomes known, the replay speed can be set, the ``n`` and ``b`` keys step ahead and back by a step of your choice, and the ``r`` key rewinds [see `PR #2882 <https://www.github.com/FlexMeasures/flexmeasures/pull/2882>`_]
* The asset listing shows asset types and supports searching and sorting by type [see `PR #2888 <https://www.github.com/FlexMeasures/flexmeasures/pull/2888>`_]
* Show a tree icon for assets of the type ``feeder`` [see `PR #3034 <https://www.github.com/FlexMeasures/flexmeasures/pull/3034>`_]

**Jobs and CLI**

* Filter the jobs on an asset's status page by type (forecasts, schedules, reports or ingestion) from a dropdown on the Jobs tab, and re-run a failed job from there or through the API, for users who may trigger that kind of job [see `PR #2879 <https://www.github.com/FlexMeasures/flexmeasures/pull/2879>`_, `PR #2880 <https://www.github.com/FlexMeasures/flexmeasures/pull/2880>`_ and `PR #2904 <https://www.github.com/FlexMeasures/flexmeasures/pull/2904>`_]
* ``flexmeasures jobs run-job --direct-run`` performs a job in the CLI process, for debugging, leaving the job's status and registries and the jobs that depend on it as they were, while whatever the job saves is still saved; for a job of an automation, a new run on demand, marked as a direct run, records its start and outcome [see `PR #1927 <https://www.github.com/FlexMeasures/flexmeasures/pull/1927>`_]
* ``flexmeasures show beliefs`` labels the time axis of its plot in local time: the timezone given with ``--timezone``, or else that of the first sensor with data, instead of UTC [see `PR #2893 <https://www.github.com/FlexMeasures/flexmeasures/pull/2893>`_]

**Access and plans**

* Consultants can also work in their clients' clients, at any depth in the consultancy chain: they can read and edit those organisations' accounts, assets, sensors, users and audit logs, administer their automations and see them in listings, and a top-level consultancy can create client accounts under a client organisation that itself has the Consultancy role [see `PR #2974 <https://www.github.com/FlexMeasures/flexmeasures/pull/2974>`_]
* Add opt-in rotating refresh tokens for API clients, with expiry, revocation, a configurable per-user family limit and a short grace period for retrying a refresh whose response was lost, while preserving existing access-token authentication [see `PR #2849 <https://www.github.com/FlexMeasures/flexmeasures/pull/2849>`_]
* Enforce plan quotas for active users, assets and client organisations, show usage and warn when a selected plan restricts it, and explain quota errors in the CLI and UI [see `PR #2748 <https://www.github.com/FlexMeasures/flexmeasures/pull/2748>`_]

Infrastructure / Support
-------------------------

**Upgrading**

* Report jobs, and the parameters and configs that reporters store, are spelled in kebab-case, which workers running an earlier version refuse, so restart the workers together with the web processes when upgrading; a reporter that saves its parameters (``save_parameters=True``, which no built-in reporter does) records under a new data source after the upgrade [see `PR #2948 <https://www.github.com/FlexMeasures/flexmeasures/pull/2948>`_ and `PR #2985 <https://www.github.com/FlexMeasures/flexmeasures/pull/2985>`_]

**Hosting and dependencies**

* Support Python 3.13 and 3.14 [see `PR #2962 <https://www.github.com/FlexMeasures/flexmeasures/pull/2962>`_]
* Upgrade to pandas 3 (pandas 2 remains supported), which requires timely-beliefs 5.0.1 or newer, so that searches with a time in a regional timezone stay right around DST changes; daily data still follows local calendar days across DST changes, offsets spelled as before pandas 3, such as an automation's ``start-offset`` of ``"HB,-3H"``, keep their meaning, and an offset that cannot be read is refused rather than skipped [see `PR #2955 <https://www.github.com/FlexMeasures/flexmeasures/pull/2955>`_, `PR #2932 <https://www.github.com/FlexMeasures/flexmeasures/pull/2932>`_, `PR #2990 <https://www.github.com/FlexMeasures/flexmeasures/pull/2990>`_ and `PR #3023 <https://www.github.com/FlexMeasures/flexmeasures/pull/3023>`_]
* Old automation runs are deleted from the database once an hour, after a time-to-live per automation type (by default 14 days for ingestion, 90 for scheduling and 60 for others), set with the new ``FLEXMEASURES_AUTOMATION_DBLOGS_TTL`` setting; each automation's latest run and failures that monitoring has not reported yet are kept [see `PR #2908 <https://www.github.com/FlexMeasures/flexmeasures/pull/2908>`_]
* The footer's *Get Support* link keeps the referrer when ``FLEXMEASURES_SUPPORT_PAGE`` is a page on the same site, so that a plugin's support form can tell which page the user came from; an external support page still gets no referrer [see `PR #2949 <https://www.github.com/FlexMeasures/flexmeasures/pull/2949>`_]

**Plugins**

* A plugin's reporter that extends the config schema of the ``PandasReporter`` or ``ProfitOrLossReporter`` records under a new data source after the upgrade, as the migration that respells stored configs in kebab-case covers only these two reporters themselves; to keep its data source, give the plugin a migration of its own that renames the stored config keys and recomputes the hash of the attributes, copying ``flexmeasures/data/migrations/versions/2c845b27d1af_spell_reporter_configs_in_kebab_case.py`` [see `PR #2985 <https://www.github.com/FlexMeasures/flexmeasures/pull/2985>`_]
* A plugin which registers no Blueprint is no longer dropped before its other registrations run, so a plugin can exist only to register automation types, data generators or critical-automation-failure hooks [see `PR #2856 <https://www.github.com/FlexMeasures/flexmeasures/pull/2856>`_]
* Show a complete, tested example of a plugin automation type in the plugin docs, including how to enable it and try out one run, and correct which rules plugin schemas need to follow [see `PR #2705 <https://www.github.com/FlexMeasures/flexmeasures/pull/2705>`_]
* ``StorageScheduler`` now also stores a ``commodity_costs`` breakdown in the job's ``scheduler_info``, for schedules with several commodities or a commodity other than electricity [see `PR #2448 <https://www.github.com/FlexMeasures/flexmeasures/pull/2448>`_]
* Saving beliefs leaves out the unchanged ones with ``drop_unchanged_beliefs`` from timely-beliefs, which FlexMeasures' own ``drop_unchanged_beliefs`` now calls, so the frame no longer switches between belief times and belief horizons on its way to the database [see `PR #2967 <https://www.github.com/FlexMeasures/flexmeasures/pull/2967>`_ and `timely-beliefs PR #214 <https://www.github.com/SeitaBV/timely-beliefs/pull/214>`_]

**Performance**

* Speed up preparing a schedule for a flex-model with many devices, such as one device per charging session, by reading each commitment's constant values once instead of off each of its thousands of one-row sub-commitments [see `PR #2516 <https://www.github.com/FlexMeasures/flexmeasures/pull/2516>`_]
* Read the beliefs of several sensors with one database query per group of sensors that share timing properties, rather than one query per sensor, for instance when showing several sensors in one chart or when a scheduler reads the signals of many sites [see `PR #2799 <https://www.github.com/FlexMeasures/flexmeasures/pull/2799>`_]

**Documentation**

* Correct the security and hosting documentation, which still said that FlexMeasures forces HTTPS in production mode and uses two-factor authentication (both opt-in settings since v0.20 and v0.27 respectively), described outdated password hashing and token internals, and showed Docker commands that the shell splits apart [see `PR #2842 <https://www.github.com/FlexMeasures/flexmeasures/pull/2842>`_]

Bugfixes
-----------

**Scheduling**

* A scheduling job whose solver needs longer than the job's timeout now gets the best schedule the solver found in time, rather than having its worker killed (failing with "Work-horse terminated unexpectedly"): HiGHS stops a margin before the job times out (10% of the timeout, at least 10 seconds), whatever time limit is configured, and the job fails clearly if no feasible schedule was found by then [see `PR #3030 <https://www.github.com/FlexMeasures/flexmeasures/pull/3030>`_]
* A storage device pinned at zero power throughout a schedule, such as a charge point without a car (its power capacity, or both its consumption and production capacity, at zero), is scheduled without a recent state-of-charge reading, rather than failing the schedule; it gets no state-of-charge constraints, as its stock cannot change [see `PR #2973 <https://www.github.com/FlexMeasures/flexmeasures/pull/2973>`_]
* When a price sensor runs out of data during a schedule, the storage scheduler uses the last available price through the end of the schedule [see `PR #2713 <https://www.github.com/FlexMeasures/flexmeasures/pull/2713>`_]
* The process scheduler can be triggered through the API, and handles prices as the storage scheduler does: it uses the last available price when a price sensor runs out of data, and when there are no prices, or too few to place the whole process, it fails with an error naming the price sensor, rather than crashing inside pandas or returning an all-zero schedule as a success [see `PR #2966 <https://www.github.com/FlexMeasures/flexmeasures/pull/2966>`_]
* A sequential schedule with a device that cannot be scheduled, by a scheduler without a fallback, now fails with a reason naming that device, the devices it left unscheduled and the ones it did schedule, rather than leaving the job the client polls deferred forever; an automation run of such a schedule records each of those jobs as failed [see `PR #2409 <https://www.github.com/FlexMeasures/flexmeasures/pull/2409>`_]
* In a flex-context with several commodity contexts, each commodity context now relaxes the constraints of its own devices and site, at its own breach prices or the default ones, also in a flex-context passed as a list (as ``flexmeasures add schedule --flex-context`` does), while breach prices set at the top level no longer apply to devices of other commodities than electricity; fields at the top level, including those stored on the asset, now count for a listed electricity context rather than being ignored (a deprecated price sensor there is rejected), and fields passed for electricity now override those stored on the asset, rather than the other way round [see `PR #2891 <https://www.github.com/FlexMeasures/flexmeasures/pull/2891>`_]
* A committed quantity far beyond the devices' flow limits, or a stock commitment on a storage with losses, no longer makes the scheduling problem infeasible under a non-convex cost curve. Should the bound on commitment deviations turn out too tight, which shows as an infeasible problem or a deviation at that bound, the scheduler solves again under a loose bound and logs an error [see `PR #2411 <https://www.github.com/FlexMeasures/flexmeasures/pull/2411>`_]

**Sensor data**

* Sensor data posted at another resolution than the sensor's is now recorded in the right amounts: kWh posted to a kW sensor is converted before it is repeated; on sensors with ``cell-method: sum`` (following the CF conventions), energy values are split when posted coarser and summed when posted finer; kW posted to a kWh sensor is converted per interval and summed (refused for sensors with another ``cell-method``); values posted with a horizon at a finer resolution are aggregated; and an unknown ``cell-method`` is refused [see `PR #2841 <https://www.github.com/FlexMeasures/flexmeasures/pull/2841>`_ and `PR #2928 <https://www.github.com/FlexMeasures/flexmeasures/pull/2928>`_]
* Getting data of a sensor with a non-zero resolution at another resolution (``GET /api/v3_0/sensors/data`` or a chart data request, with ``resolution``) keeps the resampled slots at the edges of the window that overlap it, rather than only those wholly within it, and searching beliefs with a ``resolution`` no longer fails when only one end of the window is given [see `PR #2925 <https://www.github.com/FlexMeasures/flexmeasures/pull/2925>`_]
* Reading daily sensor data through the API over a daylight saving time change no longer returns ``null`` for every day after the change; the response is now laid out on the sensor's calendar [see `PR #2907 <https://www.github.com/FlexMeasures/flexmeasures/pull/2907>`_]
* Posting an annotation again with a prior and a different end no longer fails with a server error: with ``FLEXMEASURES_ALLOW_DATA_OVERWRITE`` on, it updates the end everywhere the annotation is shown (if you may annotate all of those places), and otherwise it is refused [see `PR #2877 <https://www.github.com/FlexMeasures/flexmeasures/pull/2877>`_ and `PR #3042 <https://www.github.com/FlexMeasures/flexmeasures/pull/3042>`_]

**Reporting, forecasting and CLI**

* ``flexmeasures add report --source`` names the source in an error when no reporter can be set up from it, rather than crashing [see `PR #2804 <https://www.github.com/FlexMeasures/flexmeasures/pull/2804>`_]
* ``flexmeasures add forecasts --source`` refuses a source that stores no forecaster config, such as the source of a sum of forecasts, saying what it stores instead, rather than crashing [see `PR #2948 <https://www.github.com/FlexMeasures/flexmeasures/pull/2948>`_]
* An ``AggregatorReporter`` input that sets a search criterion the reporter sets itself, such as ``event-starts-after``, ``prior`` or ``horizons-at-most``, is refused with a message saying what to set instead, rather than crashing [see `PR #2985 <https://www.github.com/FlexMeasures/flexmeasures/pull/2985>`_]
* Correct the toy tutorial's data source IDs, so that the solar forecast is stored under the forecaster and the reports are computed by the ProfitOrLossReporter, rather than under or by whichever data source happens to have the ID the tutorial named [see `PR #2886 <https://www.github.com/FlexMeasures/flexmeasures/pull/2886>`_]

**UI**

* An asset whose graphs were never chosen shows two of its sensors as suggested graphs again, as it did before FlexMeasures v0.32, and the *Edit Graphs* dialogue starts from them, marked as suggested; removing every graph and saving now shows no graphs, rather than suggested ones, and "Use suggested graphs" in the dialogue goes back to them [see `PR #2953 <https://www.github.com/FlexMeasures/flexmeasures/pull/2953>`_]
* KPI cards now say when some selected days have no results, and that their values use only the days with results [see `PR #2824 <https://www.github.com/FlexMeasures/flexmeasures/pull/2824>`_]
* In the Charge Points chart, a Power flow by type graph now shows only the charge points power also when its title starts with a lowercase letter [see `PR #2803 <https://www.github.com/FlexMeasures/flexmeasures/pull/2803>`_]
* An asset's properties page no longer suggests setting ``group`` to the parent asset when the asset's flex-model references that parent as its group already [see `PR #2959 <https://www.github.com/FlexMeasures/flexmeasures/pull/2959>`_]
* Pages for recovering a password or entering a two-factor login code show each message once, rather than twice, such as "Instructions to reset your password have been sent to ..." [see `PR #3020 <https://www.github.com/FlexMeasures/flexmeasures/pull/3020>`_]


v1.1.4 | December 14, 2026
============================

.. warning:: FlexMeasures v1.1.0 to v1.1.3, and every release before v1.0.4, do not keep pandas below 3, so a fresh install of one of them on Python 3.11 or newer now gets pandas 3, which they do not support:
             for instance, a schedule with a flex-config field given as time segments fails.
             Upgrade to v1.1.4 (or v1.0.4) or later, or install ``pandas<3`` along with them.
             Separately, with ``SENTRY_DSN`` set, all 1.0.x and 1.1.x releases (v1.0.4 and v1.1.4 too) fail to start if pip installs sentry-sdk 3: install ``sentry-sdk<3`` along with them (see issue #3062 on GitHub).

Bugfixes
-----------
* When requesting an API token, an access token sent along no longer counts as a signed-in session, so a user who logs in with a second factor cannot get a token with their password alone [see `GHSA-v959-v38h-wh9r <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-v959-v38h-wh9r>`_]
* Require pandas below 3: timely-beliefs 5.0.0 no longer keeps pandas below 3, and on pandas 3 a schedule with a flex-config field given as time segments failed, as pandas 3 removed ``fillna(method=...)``; pandas 3 is supported from v1.2.0 on [see `PR #2955 <https://www.github.com/FlexMeasures/flexmeasures/pull/2955>`_]
* A schedule that equals one computed earlier under the same flex config is saved again if a schedule from another flex config was saved in between, so that it is the one shown on the sensor page and returned by the sensor data endpoint (also for forecasts and reports under several configs); the docs now recommend sensor references for flex-model values that change over time, which keeps such schedules under one data source [see `PR #3018 <https://www.github.com/FlexMeasures/flexmeasures/pull/3018>`_]
* Queue a report job for a reporter that takes no input, such as one that reads a site's devices from its flex-config: the job's ``input`` and ``output`` are validated with the reporter's own fields, instead of always needing at least one input, and a report job that has no sensor to read from or record on is refused, rather than failing with a server error or in the worker [see `PR #2972 <https://www.github.com/FlexMeasures/flexmeasures/pull/2972>`_]
* Default a storage's ``soc-min`` to 0 again, as before v1.0.0: a flex-model without a ``soc-min`` behaves like ``soc-min: 0``, so a battery is no longer scheduled into a negative state of charge, and a ``soc-usage`` beyond what the stock holds is left out at the ``soc-delta-breach-price`` (or, with ``relax-soc-constraints`` off, makes the schedule infeasible); the toy battery now also sets ``soc-min`` explicitly [see `PR #2884 <https://www.github.com/FlexMeasures/flexmeasures/pull/2884>`_]
* Future regressors from sensors that only ever record forecasts (no belief is ever realized by the sensor's knowledge horizon, e.g. weather forecasts) no longer drop out of the forecasting pipeline's training window entirely; the training window now falls back to the latest forecast per event where no realized belief exists; for market data such as day-ahead prices, set the sensor's knowledge horizon to the gate closure instead, under which prices recorded after it already count as realized (whatever their source, so a forecast recorded between gate closure and publication stands in until the published price is recorded) [see `PR #2373 <https://www.github.com/FlexMeasures/flexmeasures/pull/2373>`_]
* Dict-typed CLI options such as ``flexmeasures add forecasts --model-params`` now parse their JSON (or Python-literal) argument instead of failing schema validation with "Not a valid mapping type"; an argument that parses to something other than a mapping is now reported as such by the option itself [see `PR #2373 <https://www.github.com/FlexMeasures/flexmeasures/pull/2373>`_]
* Saving from the UI's flex-context editor no longer deletes the fields it does not edit, such as ``relax-constraints`` set through the API; in a commodity tab, such fields are now also shown as uneditable [see `PR #2892 <https://www.github.com/FlexMeasures/flexmeasures/pull/2892>`_]


v1.0.4 | December 14, 2026
============================

.. warning:: FlexMeasures v1.0.3 and earlier do not keep pandas below 3, so a fresh install of one of them on Python 3.11 or newer now gets pandas 3, which they do not support:
             for instance, a schedule with a flex-config field given as time segments fails.
             Upgrade to v1.0.4 or later, or install ``pandas<3`` along with them.
             Separately, with ``SENTRY_DSN`` set, all 1.0.x and 1.1.x releases (v1.0.4 and v1.1.4 too) fail to start if pip installs sentry-sdk 3: install ``sentry-sdk<3`` along with them (see issue #3062 on GitHub).

Infrastructure / Support
-------------------------
* The ``latest`` tag of the FlexMeasures Docker image always points to the newest release, also when a patch release for an older version is published at the same time [see `PR #2895 <https://www.github.com/FlexMeasures/flexmeasures/pull/2895>`_]
* The documentation builds again, and a second FlexMeasures app can be started in the same process: the task dashboard's admin guard is added only once [see `PR #2896 <https://www.github.com/FlexMeasures/flexmeasures/pull/2896>`_]

Bugfixes
-----------
* When requesting an API token, an access token sent along no longer counts as a signed-in session, so a user who logs in with a second factor cannot get a token with their password alone [see `GHSA-v959-v38h-wh9r <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-v959-v38h-wh9r>`_]
* Require pandas below 3: timely-beliefs 5.0.0 no longer keeps pandas below 3, and on pandas 3 a schedule with a flex-config field given as time segments failed, as pandas 3 removed ``fillna(method=...)``; pandas 3 is supported from v1.2.0 on [see `PR #2955 <https://www.github.com/FlexMeasures/flexmeasures/pull/2955>`_]
* Default a storage's ``soc-min`` to 0 again, as before v1.0.0: a flex-model without a ``soc-min`` behaves like ``soc-min: 0``, so a battery is no longer scheduled into a negative state of charge, and a ``soc-usage`` beyond what the stock holds makes the schedule infeasible again; the toy battery now also sets ``soc-min`` explicitly [see `PR #2884 <https://www.github.com/FlexMeasures/flexmeasures/pull/2884>`_]


v1.1.3 | November 29, 2026
============================

Infrastructure / Support
-------------------------
* The ``latest`` tag of the FlexMeasures Docker image always points to the newest release, also when a patch release for an older version is published at the same time [see `PR #2895 <https://www.github.com/FlexMeasures/flexmeasures/pull/2895>`_]

Bugfixes
-----------
* A ``soc-usage`` or ``soc-gain`` forecast that outruns what a device can deliver no longer makes the whole schedule fail: by default, the scheduler leaves the excess out as a last resort, at the new flex-context field ``soc-delta-breach-price``, and warns how much it left out [see `PR #2920 <https://www.github.com/FlexMeasures/flexmeasures/pull/2920>`_]
* Saving beliefs that overlap stored ones in the hour that an autumn clock change repeats no longer fails with "Categorical categories must be unique" or keeps unchanged beliefs as new, when the new beliefs are in local time [see `PR #2869 <https://www.github.com/FlexMeasures/flexmeasures/pull/2869>`_]
* Running a forecast no longer mutes all warnings for the rest of the process (for instance, in a worker); only warnings raised while fitting the model are muted [see `PR #2890 <https://www.github.com/FlexMeasures/flexmeasures/pull/2890>`_]
* ``PandasReporter`` configurations may again use ``reindex_like`` and ``nearest``, which the allow-list of v1.1.2 refused, so automations running such configurations failed every run [see `PR #2917 <https://www.github.com/FlexMeasures/flexmeasures/pull/2917>`_]
* Cleaning up an abandoned scheduling job no longer stops the worker [see `PR #2900 <https://www.github.com/FlexMeasures/flexmeasures/pull/2900>`_]


v1.1.2 | November 23, 2026
============================

.. warning:: This is a security release, which fixes 13 security advisories (linked under *Bugfixes*). We recommend that all hosts upgrade.
             Some fixes change what API clients and users may do: read the :ref:`breaking and behaviour changes <v1.1.2-behaviour-changes>` before upgrading.

.. important:: **What to do**

   1. *Before upgrading,* check these settings:

      - With ``SECURITY_TWO_FACTOR = True``, scripts that log in with email and password (such as ``flexmeasures-client``) get ``401``. Set ``FLEXMEASURES_ALLOW_PASSWORD_TOKENS_WITH_2FA = True`` to keep them working for now.
      - Behind a reverse proxy, set ``FLEXMEASURES_TRUSTED_PROXIES`` (usually ``1``).
      - If monitoring calls the task-check endpoint, set ``FLEXMEASURES_TASK_CHECK_AUTH_TOKEN``.
      - If another site shows FlexMeasures pages in a frame, allow it in ``FLEXMEASURES_SECURITY_HEADERS``.
      - If report configurations use ``eval``, ``query``, ``pipe`` or other methods outside the new allow-list, they are refused; trusted ones can go in ``FLEXMEASURES_REPORTER_VALIDATION_SKIP_METHODS``.

   2. Upgrade, and run ``flexmeasures db upgrade``.
   3. Tell your API users: send tokens in the ``Authorization`` header (``?auth_token=`` gives ``400``), and expect ``401`` for an unknown email address and ``429`` after repeated failed logins.
   4. *After upgrading,* run the "Checking whether this was used against you" steps of every advisory linked below.

.. warning:: Upgrading to this version requires running ``flexmeasures db upgrade`` (you can create a backup first with ``flexmeasures db-ops dump``).
             A data migration records which user each existing automation runs as, so that its runs are checked against that user's permissions.

.. note:: These fixes prevent misuse from now on, but do not undo what happened before the upgrade.
          Data stored before upgrading stays as it is, such as flex-contexts naming other organisations' sensors, assets linked to other organisations' assets, and stored forecast and report configurations.

.. _v1.1.2-behaviour-changes:

Breaking and behaviour changes
--------------------------------
* So that a password alone no longer gets around two-factor authentication, servers with ``SECURITY_TWO_FACTOR`` refuse API tokens to users who log in with a second factor (which FlexMeasures sets up for every user) and who send only their email address and password (``401``). This affects scripts that log in with a password, such as those using ``flexmeasures-client``. To keep them working for now, set ``FLEXMEASURES_ALLOW_PASSWORD_TOKENS_WITH_2FA = True`` [see `GHSA-fpjm-9386-7qfc <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-fpjm-9386-7qfc>`_]
* So that a browser session left open cannot be turned into an API token, ``/api/requestAuthToken`` asks for the password also from logged-in users, and gives deactivated users no token (``401``) [see `GHSA-fpjm-9386-7qfc <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-fpjm-9386-7qfc>`_]
* So that nobody can find out which email addresses have an account, ``/api/requestAuthToken`` answers an unknown email address with ``401`` (like a wrong password) instead of ``404``, and the login and "forgot password" forms answer the same for every email address [see `GHSA-c389-q948-63qp <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-c389-q948-63qp>`_]
* To stop password guessing, logins and token requests are refused for a while (``429``) after repeated failures for the same email address. Behind a reverse proxy, set ``FLEXMEASURES_TRUSTED_PROXIES`` (see :ref:`trusted_proxies_config`), or all clients share one count. The limits can be tuned (see :ref:`rate-limiting-config`) [see `GHSA-c389-q948-63qp <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-c389-q948-63qp>`_]
* API tokens in the URL end up in logs and browser histories, so ``?auth_token=`` is refused (``400``); send tokens in the ``Authorization`` header
* New passwords need at least 12 characters (``SECURITY_PASSWORD_LENGTH_MIN``); existing passwords keep working
* To limit what a stolen login cookie is worth, "remember me" lasts two weeks instead of a year (``REMEMBER_COOKIE_DURATION``)
* Against clickjacking, other sites can no longer show FlexMeasures pages in a frame; to allow a site you trust, see ``FLEXMEASURES_SECURITY_HEADERS``
* For privacy, Sentry no longer receives email addresses, usernames or IP addresses; to send them again, add ``"send_default_pii": True`` to ``FLEXMEASURES_SENTRY_CONFIG``
* An empty ``FLEXMEASURES_TASK_CHECK_AUTH_TOKEN`` no longer lets every caller of the task-check endpoint in; configure a token if your monitoring uses it
* So that account-admins cannot take over more privileged accounts, they can no longer change the email address, active status or password of admins in their organisation. Email changes are mailed to the previous address, so changing one needs working outgoing mail [see `GHSA-xwr3-cmv2-g775 <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-xwr3-cmv2-g775>`_]
* Only admins can change an organisation's account roles, the ``consultant`` role can only be given in organisations with the ``Consultancy`` account role, and plain members can no longer edit their organisation [see `GHSA-rc69-6phf-5h43 <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-rc69-6phf-5h43>`_]
* So that schedules cannot read or overwrite other organisations' data, storing a flex-context or flex-model, or triggering a schedule, requires access to the sensors it names (``403``); users other than admins can no longer name public sensors as schedule outputs [see `GHSA-x98q-2gvh-7792 <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-x98q-2gvh-7792>`_]
* An asset can only get a parent asset in another organisation if the user may add assets there (``422``, or ``403`` when copying); existing links stay [see `GHSA-qx35-pwfp-h964 <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-qx35-pwfp-h964>`_]
* The forecast trigger and forecast automations refuse settings meant for the CLI, which could write files on the server (``model-save-dir``, ``output-path``) or overload it (``model-params`` beyond set bounds) (``422``) [see `GHSA-276c-54vm-4px2 <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-276c-54vm-4px2>`_]
* So that one organisation cannot tie up the workers all organisations share, automations that users other than admins set up through the API may not run more often than ``FLEXMEASURES_AUTOMATION_MIN_INTERVAL`` allows (by default hourly for forecasting, every minute for ingestion and every 15 minutes for other types), and count against the trigger rate limit; existing automations keep their schedule
* The task dashboard (``/tasks``) is for admins only, in every mode; admin-readers may only look

Bugfixes
-----------
* ``PandasReporter`` configurations could write files on the worker and run code; they are now limited to a list of pandas transformations [see `GHSA-82g5-rfpw-mfv3 <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-82g5-rfpw-mfv3>`_]
* The ``custom-scheduler`` attribute could make FlexMeasures import modules or run files; it now only takes the name of a registered scheduler (see :ref:`plugin_customization`). Also, ``flexmeasures delete sensor`` no longer fails for every sensor when one automation cannot be resolved [see `GHSA-5x23-phrv-wr56 <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-5x23-phrv-wr56>`_]
* Asset, organisation and group names could run script on the dashboard map [see `GHSA-4p5x-7hf4-mhwj <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-4p5x-7hf4-mhwj>`_]
* Names and annotations could run script when a chart URL was opened in the browser [see `GHSA-jfmf-jvvq-p7wf <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-jfmf-jvvq-p7wf>`_]
* Schedules, forecasts, reports and automations could read from or record on other organisations' sensors [see `GHSA-x98q-2gvh-7792 <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-x98q-2gvh-7792>`_]
* The forecast trigger and forecast automations accepted settings meant for the CLI only [see `GHSA-276c-54vm-4px2 <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-276c-54vm-4px2>`_]
* Members could change their organisation's account roles [see `GHSA-rc69-6phf-5h43 <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-rc69-6phf-5h43>`_]
* Account-admins and consultants could take over the accounts of more privileged users [see `GHSA-xwr3-cmv2-g775 <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-xwr3-cmv2-g775>`_]
* ``/api/requestAuthToken`` issued tokens without the second factor, and to logged-in sessions without the password [see `GHSA-fpjm-9386-7qfc <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-fpjm-9386-7qfc>`_]
* Assets could be linked, copied and deleted across organisations without the permissions for it, and asset pages showed parts of other organisations' assets [see `GHSA-qx35-pwfp-h964 <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-qx35-pwfp-h964>`_]
* Making an asset its own ancestor made requests loop forever [see `GHSA-2v6m-mrjj-2hhq <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-2v6m-mrjj-2hhq>`_]
* The schedule status endpoint showed jobs without checking access to their asset or sensor, and admin-readers could requeue jobs on the task dashboard [see `GHSA-9fqh-j9m7-pv7h <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-9fqh-j9m7-pv7h>`_]
* Passwords could be guessed without limit, and login, token and password recovery requests revealed which email addresses have an account [see `GHSA-c389-q948-63qp <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-c389-q948-63qp>`_]

Infrastructure / Support
-------------------------
* Every response carries security headers against content sniffing, framing and leaking URLs (``FLEXMEASURES_SECURITY_HEADERS``)
* Login cookies are ``SameSite=Lax`` and ``HttpOnly``, and ``Secure`` when ``FLEXMEASURES_FORCE_HTTPS`` is on
* So that large uploads cannot exhaust a server's memory, request bodies are limited to ``FLEXMEASURES_MAX_SENSOR_DATA_INGESTION_BYTES`` (3.1 MB by default; ``413`` above it)
* To help notice attacks, logins, failed logins and token requests are logged, with the client's address (behind a proxy, with ``FLEXMEASURES_TRUSTED_PROXIES``)
* Requests can no longer add fake lines to the logs
* Text that users typed is escaped wherever pages show it, including the audit log and the tables of users, assets and organisations
* The task-check endpoint no longer reveals the server's mode
* Data sources of automations on public assets no longer reveal their configuration to every user, nor can other users' automations use them
* ``"send_default_pii": True`` in ``FLEXMEASURES_SENTRY_CONFIG`` no longer fails with a ``TypeError``


v1.0.3 | November 23, 2026
============================

.. warning:: This is a security release, which fixes 12 security advisories (linked under *Bugfixes*). We recommend that all hosts upgrade.
             Some fixes change what API clients and users may do: read the :ref:`breaking and behaviour changes <v1.0.3-behaviour-changes>` before upgrading.

.. important:: **What to do**

   1. *Before upgrading,* check these settings:

      - With ``SECURITY_TWO_FACTOR = True``, scripts that log in with email and password (such as ``flexmeasures-client``) get ``401``. Set ``FLEXMEASURES_ALLOW_PASSWORD_TOKENS_WITH_2FA = True`` to keep them working for now.
      - Behind a reverse proxy, set ``FLEXMEASURES_TRUSTED_PROXIES`` (usually ``1``).
      - If monitoring calls the task-check endpoint, set ``FLEXMEASURES_TASK_CHECK_AUTH_TOKEN``.
      - If another site shows FlexMeasures pages in a frame, allow it in ``FLEXMEASURES_SECURITY_HEADERS``.

   2. Upgrade.
   3. Tell your API users: send tokens in the ``Authorization`` header (``?auth_token=`` gives ``400``), and expect ``401`` for an unknown email address and ``429`` after repeated failed logins.
   4. *After upgrading,* run the "Checking whether this was used against you" steps of every advisory linked below.

.. note:: These fixes prevent misuse from now on, but do not undo what happened before the upgrade.
          Data stored before upgrading stays as it is, such as flex-contexts naming other organisations' sensors, assets linked to other organisations' assets, and stored forecast configurations.

.. _v1.0.3-behaviour-changes:

Breaking and behaviour changes
--------------------------------
* So that a password alone no longer gets around two-factor authentication, servers with ``SECURITY_TWO_FACTOR`` refuse API tokens to users who log in with a second factor (which FlexMeasures sets up for every user) and who send only their email address and password (``401``). This affects scripts that log in with a password, such as those using ``flexmeasures-client``. To keep them working for now, set ``FLEXMEASURES_ALLOW_PASSWORD_TOKENS_WITH_2FA = True`` [see `GHSA-fpjm-9386-7qfc <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-fpjm-9386-7qfc>`_]
* So that a browser session left open cannot be turned into an API token, ``/api/requestAuthToken`` asks for the password also from logged-in users, and gives deactivated users no token (``401``) [see `GHSA-fpjm-9386-7qfc <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-fpjm-9386-7qfc>`_]
* So that nobody can find out which email addresses have an account, ``/api/requestAuthToken`` answers an unknown email address with ``401`` (like a wrong password) instead of ``404``, and the login and "forgot password" forms answer the same for every email address [see `GHSA-c389-q948-63qp <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-c389-q948-63qp>`_]
* To stop password guessing, logins and token requests are refused for a while (``429``) after repeated failures for the same email address. Behind a reverse proxy, set ``FLEXMEASURES_TRUSTED_PROXIES`` (see :ref:`trusted_proxies_config`), or all clients share one count. The limits can be tuned (see :ref:`rate-limiting-config`) [see `GHSA-c389-q948-63qp <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-c389-q948-63qp>`_]
* API tokens in the URL end up in logs and browser histories, so ``?auth_token=`` is refused (``400``); send tokens in the ``Authorization`` header
* New passwords need at least 12 characters (``SECURITY_PASSWORD_LENGTH_MIN``); existing passwords keep working
* To limit what a stolen login cookie is worth, "remember me" lasts two weeks instead of a year (``REMEMBER_COOKIE_DURATION``)
* Against clickjacking, other sites can no longer show FlexMeasures pages in a frame; to allow a site you trust, see ``FLEXMEASURES_SECURITY_HEADERS``
* For privacy, Sentry no longer receives email addresses, usernames or IP addresses; to send them again, add ``"send_default_pii": True`` to ``FLEXMEASURES_SENTRY_CONFIG``
* An empty ``FLEXMEASURES_TASK_CHECK_AUTH_TOKEN`` no longer lets every caller of the task-check endpoint in; configure a token if your monitoring uses it
* So that account-admins cannot take over more privileged accounts, they can no longer change the email address, active status or password of admins in their organisation. Email changes are mailed to the previous address, so changing one needs working outgoing mail [see `GHSA-xwr3-cmv2-g775 <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-xwr3-cmv2-g775>`_]
* Only admins can change an organisation's account roles, the ``consultant`` role can only be given in organisations with the ``Consultancy`` account role, and plain members can no longer edit their organisation [see `GHSA-rc69-6phf-5h43 <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-rc69-6phf-5h43>`_]
* So that schedules cannot read or overwrite other organisations' data, storing a flex-context or flex-model, or triggering a schedule, requires access to the sensors it names (``403``); users other than admins can no longer name public sensors as schedule outputs [see `GHSA-x98q-2gvh-7792 <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-x98q-2gvh-7792>`_]
* An asset can only get a parent asset in another organisation if the user may add assets there (``422``, or ``403`` when copying); existing links stay [see `GHSA-qx35-pwfp-h964 <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-qx35-pwfp-h964>`_]
* The forecast trigger refuses settings meant for the CLI, which could write files on the server (``model-save-dir``, ``output-path``) or overload it (``model-params`` beyond set bounds) (``422``) [see `GHSA-276c-54vm-4px2 <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-276c-54vm-4px2>`_]
* The task dashboard (``/tasks``) is for admins only, in every mode; admin-readers may only look

Bugfixes
-----------
* The ``custom-scheduler`` attribute could make FlexMeasures import modules or run files; it now only takes the name of a registered scheduler (see :ref:`plugin_customization`). [see `GHSA-5x23-phrv-wr56 <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-5x23-phrv-wr56>`_]
* Asset, organisation and group names could run script on the dashboard map [see `GHSA-4p5x-7hf4-mhwj <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-4p5x-7hf4-mhwj>`_]
* Names and annotations could run script when a chart URL was opened in the browser [see `GHSA-jfmf-jvvq-p7wf <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-jfmf-jvvq-p7wf>`_]
* Schedules and forecasts could read from or record on other organisations' sensors [see `GHSA-x98q-2gvh-7792 <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-x98q-2gvh-7792>`_]
* The forecast trigger accepted settings meant for the CLI only [see `GHSA-276c-54vm-4px2 <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-276c-54vm-4px2>`_]
* Members could change their organisation's account roles [see `GHSA-rc69-6phf-5h43 <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-rc69-6phf-5h43>`_]
* Account-admins and consultants could take over the accounts of more privileged users [see `GHSA-xwr3-cmv2-g775 <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-xwr3-cmv2-g775>`_]
* ``/api/requestAuthToken`` issued tokens without the second factor, and to logged-in sessions without the password [see `GHSA-fpjm-9386-7qfc <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-fpjm-9386-7qfc>`_]
* Assets could be linked, copied and deleted across organisations without the permissions for it, and asset pages showed parts of other organisations' assets [see `GHSA-qx35-pwfp-h964 <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-qx35-pwfp-h964>`_]
* Making an asset its own ancestor made requests loop forever [see `GHSA-2v6m-mrjj-2hhq <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-2v6m-mrjj-2hhq>`_]
* The schedule status endpoint showed jobs without checking access to their asset or sensor, and admin-readers could requeue jobs on the task dashboard [see `GHSA-9fqh-j9m7-pv7h <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-9fqh-j9m7-pv7h>`_]
* Passwords could be guessed without limit, and login, token and password recovery requests revealed which email addresses have an account [see `GHSA-c389-q948-63qp <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-c389-q948-63qp>`_]
* Apply storage losses to the starting stock of a state of charge shared by several devices, so its scheduled state of charge no longer drifts above the one the scheduler planned with [see `PR #2838 <https://www.github.com/FlexMeasures/flexmeasures/pull/2838>`_]

Infrastructure / Support
-------------------------
* Require SQLAlchemy below 2.1, which v1.0 does not support (for instance, ``flexmeasures delete beliefs`` fails on it); upgrade to v1.1 to use SQLAlchemy 2.1 [see `PR #2596 <https://www.github.com/FlexMeasures/flexmeasures/pull/2596>`_ and `PR #2831 <https://www.github.com/FlexMeasures/flexmeasures/pull/2831>`_]
* Every response carries security headers against content sniffing, framing and leaking URLs (``FLEXMEASURES_SECURITY_HEADERS``)
* Login cookies are ``SameSite=Lax`` and ``HttpOnly``, and ``Secure`` when ``FLEXMEASURES_FORCE_HTTPS`` is on
* So that large uploads cannot exhaust a server's memory, request bodies are limited to ``FLEXMEASURES_MAX_SENSOR_DATA_INGESTION_BYTES`` (3.1 MB by default; ``413`` above it)
* To help notice attacks, logins, failed logins and token requests are logged, with the client's address (behind a proxy, with ``FLEXMEASURES_TRUSTED_PROXIES``)
* Requests can no longer add fake lines to the logs
* Text that users typed is escaped wherever pages show it, including the asset tree, the audit log and the tables of users, assets and organisations
* The task-check endpoint no longer reveals the server's mode
* ``"send_default_pii": True`` in ``FLEXMEASURES_SENTRY_CONFIG`` no longer fails with a ``TypeError``


v1.1.1 | November 11, 2026
============================

Infrastructure / Support
-------------------------
* Generate the temporary password of a newly created user, and of a user whose password is reset, with a cryptographically secure random source [see `PR #2855 <https://www.github.com/FlexMeasures/flexmeasures/pull/2855>`_]
* Upgrade Pillow to 13.0.0, dnspython to 2.9.2, filelock to 4.2.10 and setuptools to 84.2.1 in the locked dependencies (which the Docker image installs), past their security advisories, and require at least Pillow 13.0.0 and setuptools 84.1.0; on Python 3.10, which those Pillow, dnspython and filelock versions no longer support, the earlier versions remain [see `PR #2861 <https://www.github.com/FlexMeasures/flexmeasures/pull/2861>`_]

Bugfixes
-----------
* Apply storage losses to the starting stock of a state of charge shared by several devices, so its scheduled state of charge no longer drifts above the one the scheduler planned with [see `PR #2838 <https://www.github.com/FlexMeasures/flexmeasures/pull/2838>`_]
* Hovering anywhere over a session in the Charge Points chart shows its tooltip again, listing all of the session's timestamps, as it did before the move to ECharts, without highlighting another charger's session; also, a chart's tooltip no longer shows a point from a neighbouring subplot [see `PR #2829 <https://www.github.com/FlexMeasures/flexmeasures/pull/2829>`_]
* Show the child asset creation button to consultants working on a client organisation's assets [see `PR #2851 <https://www.github.com/FlexMeasures/flexmeasures/pull/2851>`_]
* Stop warning on startup that python-dotenv could not parse a statement in ``flexmeasures.cfg``, which happened in every Docker container since v1.1.0 [see `PR #2845 <https://www.github.com/FlexMeasures/flexmeasures/pull/2845>`_]
* Rename the automation API field ``schedule-revision`` to ``revision``, as it counts resets of the automation's recurrence and is unrelated to schedules; read-only, in automation responses and their ``run-stats`` [see `PR #2859 <https://www.github.com/FlexMeasures/flexmeasures/pull/2859>`_]
* Handle each failed job of a worker on several queues, such as one started with ``flexmeasures jobs run-worker --queue "scheduling|forecasting"``, with the exception handler of the job's own queue, so a failed forecasting job counts its failures in its meta and, if an automation created it, is recorded as failed in the automation run [see `PR #2850 <https://www.github.com/FlexMeasures/flexmeasures/pull/2850>`_]
* Require rq below version 3, on which ``flexmeasures jobs run-job`` crashed, as a fresh ``pip install flexmeasures`` has picked up since rq 3.0.0 came out on October 28 [see `PR #2860 <https://www.github.com/FlexMeasures/flexmeasures/pull/2860>`_]


v1.1.0 | November 5, 2026
============================

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/v110-automations/>`_.

.. warning:: Upgrading to this version requires running ``flexmeasures db upgrade`` (you can create a backup first with ``flexmeasures db-ops dump``).
             If you maintain indexes of your own on the ``timed_belief`` table, the upgrade will advise you on indexes it made redundant.

             The upgrade also reorganises data sources, so prepare it as follows:

             1. Run ``flexmeasures jobs check-source-references``, which lists jobs waiting in Redis that refer to a source the upgrade will merge away; wait for them or cancel them, as they would fail afterwards.
             2. Stop your workers, and run the upgrade **before** deploying the new code: a worker still running the previous version records under a source belonging to no organisation.
             3. Run the upgrade. It changes data sources in two ways:

                - Each data source is coupled to the organisation it records for. Where a source recorded for several organisations, the upgrade stops and names those sources rather than picking one; rerun the upgrade with ``-x split-shared-sources=true`` to give each of those organisations its own source. A shared source of a generator version that a newer one has replaced is left belonging to no organisation instead, since nothing records under it again.
                - Identical data sources are merged, as the database now refuses duplicates. Their beliefs, annotations and other references move over, and stored source IDs, such as the ``sources`` a sensor reference in a flex-context filters on, are pointed at the source they were merged into.

             In both cases, the source that recorded most recently keeps its ID. Where something outside FlexMeasures refers to a source by ID, choose yourself with ``-x keep-source``, which you can repeat:
             ``-x keep-source=<source id>:<organisation id>`` names the organisation that keeps a shared source's ID, and ``-x keep-source=<source id>`` names the duplicate that keeps its ID.
             The upgrade prints what it split and merged, so anyone referring to a source by ID can switch over [see `PR #2634 <https://www.github.com/FlexMeasures/flexmeasures/pull/2634>`_, `PR #2613 <https://www.github.com/FlexMeasures/flexmeasures/pull/2613>`_ and `PR #2758 <https://www.github.com/FlexMeasures/flexmeasures/pull/2758>`_]

.. note:: A scheduler's data source now also records the flex config it computed under, so a sensor can carry schedules from several configs, the way it already could for forecasts.
          Select a data source on the sensor page to see the schedule computed under one configuration.

.. _v1.1.0-add-report-warning:

.. warning:: If you run ``flexmeasures add report`` (for instance, in a cron job), it now saves the reporter's config on the report's data source by default, so its first run after upgrading records under a new data source.
             Point anything that refers to the old data source by ID at the new one, or add ``--no-save-config`` to keep recording under the old one [see `PR #2764 <https://www.github.com/FlexMeasures/flexmeasures/pull/2764>`_]

.. _v1.1.0-roles-warning:

.. warning:: The upgrade gives every existing user the new ``account-member`` role.
             To give a user the narrower reader or data-integrator access instead, assign them the ``account-reader`` or ``account-data-integrator`` role, and then remove their ``account-member`` role.

.. warning:: The API's rate limits are now counted per organisation rather than per user, so all users and integrations of an organisation share one budget.
             Before upgrading, hosts should check the limits of organisations with several users or integrations; see :ref:`Plans and rate limits <v1.1.0-rate-limits>`.

New features
-------------

**Automations**

* Automations: recurring tasks defined per asset, which compute forecasts, schedules or reports on a cron recurrence read in the automation's own timezone, defined from the CLI, the API or the UI, and dispatched once a minute by ``flexmeasures jobs run-automations``; see :ref:`automations` for what they do, and `Automations, in detail`_ for what each pull request contributed

**Data sources and sensor data**

* When uploading sensor data, you can now set the time prior to which the data was recorded, such as when moving historical data from another system together with its original recording times [see `PR #2722 <https://www.github.com/FlexMeasures/flexmeasures/pull/2722>`_ and `PR #2734 <https://www.github.com/FlexMeasures/flexmeasures/pull/2734>`_]
* Inspect the full record of the data source selected on a sensor page, backed by a new API endpoint (``[GET] /sources/(id)``) [see `PR #2290 <https://www.github.com/FlexMeasures/flexmeasures/pull/2290>`_]

**Plans and rate limits**

* Hover over an organisation's plan on its page to see its effective API rate limits [see `PR #2524 <https://www.github.com/FlexMeasures/flexmeasures/pull/2524>`_]

**Reporting and forecasting**

* The ``AggregatorReporter`` can report the measured aggregate of a device group, taking the group's devices, their sign convention and the output sensor from the flex-config that scheduling already uses, and can narrow the members to a category (such as every PV installation) [see `PR #2648 <https://www.github.com/FlexMeasures/flexmeasures/pull/2648>`_]
* Where some members of a device group did not report an event, its aggregate is computed from those that did, under a data source of its own that names the missing members; the asset's status page shows such an aggregate once it goes stale [see `PR #2648 <https://www.github.com/FlexMeasures/flexmeasures/pull/2648>`_ and `PR #2741 <https://www.github.com/FlexMeasures/flexmeasures/pull/2741>`_]
* Run one-off reports as background jobs from the CLI or the asset API, with sensor-level authorization and a dedicated reporting worker queue [see `PR #2298 <https://www.github.com/FlexMeasures/flexmeasures/pull/2298>`_]
* Try out a forecast without recording it, using ``flexmeasures add forecasts --dry-run``, which reports the sensor, data source, number of beliefs and event range it would have saved [see `PR #2483 <https://www.github.com/FlexMeasures/flexmeasures/pull/2483>`_]
* Tell a forecaster which data sources hold the truth about the sensor it forecasts, as its regressors already could, so that a sensor that several sources report on is trained on the ones you trust [see `PR #2542 <https://www.github.com/FlexMeasures/flexmeasures/pull/2542>`_ and `PR #2627 <https://www.github.com/FlexMeasures/flexmeasures/pull/2627>`_]
* Forecasters, schedulers and reporters can now clean the data they read with a ``lower``, ``upper`` or ``snap`` bound, so that a sensor with implausible readings can be used without first correcting it at the source [see `PR #2555 <https://www.github.com/FlexMeasures/flexmeasures/pull/2555>`_, `PR #2561 <https://www.github.com/FlexMeasures/flexmeasures/pull/2561>`_, `PR #2627 <https://www.github.com/FlexMeasures/flexmeasures/pull/2627>`_ and `PR #2655 <https://www.github.com/FlexMeasures/flexmeasures/pull/2655>`_]

**UI**

* The asset's status page splits its sensor data and its jobs over two tabs, of which only the opened one loads its data, and it opens the tab you last looked at [see `PR #2470 <https://www.github.com/FlexMeasures/flexmeasures/pull/2470>`_]
* Browse an asset's jobs page by page, so that status pages with long job histories load faster; the jobs API supports optional pagination, while existing requests still return the full list [see `PR #2619 <https://www.github.com/FlexMeasures/flexmeasures/pull/2619>`_]
* Both tabs of an asset's status page name the asset each row belongs to, and the jobs tab also lists the jobs of its sub-assets, which you can switch off per session [see `PR #2500 <https://www.github.com/FlexMeasures/flexmeasures/pull/2500>`_]
* Add annotation labels to sensor data from the sensor page, over a time range selected on the chart or at an instant clicked on it, and delete annotations from its **Delete data** panel, backed by a new API endpoint (``[DELETE] /sensors/(id)/annotations``) [see `PR #2570 <https://www.github.com/FlexMeasures/flexmeasures/pull/2570>`_]
* Annotation labels on sensor and asset charts no longer flicker, can be pinned by clicking their range, no longer overlap when pinned and hovered, and show their source and timing on hover; fast chart tooltips show only value and time by default (plus the sensor on asset charts), with a *Full belief info* switch for the rest [see `PR #2575 <https://www.github.com/FlexMeasures/flexmeasures/pull/2575>`_]
* Changing the selected time range on an asset or sensor chart only loads the data that is new, which makes stepping through or extending a long period much faster [see `PR #2433 <https://www.github.com/FlexMeasures/flexmeasures/pull/2433>`_]
* The statistics table on a sensor page shows all data sources together by default, as the graph does [see `PR #2462 <https://www.github.com/FlexMeasures/flexmeasures/pull/2462>`_]
* The asset lists on an organisation's page and on the asset overview show only top-level assets by default, so that sites are no longer buried among their sub-assets; untick *Top-level only* for the whole tree, or tick *Include public assets*, which is off by default [see `PR #2523 <https://www.github.com/FlexMeasures/flexmeasures/pull/2523>`_]
* Graph and flex-config sensor searches hide public assets unless *Include public assets* is checked, and wait for a keyword, unit or explicit request before loading results [see `PR #2775 <https://www.github.com/FlexMeasures/flexmeasures/pull/2775>`_]
* The audit log of a device group (the asset that devices name as their ``group`` in their flex-model) notes which devices join or leave it, also when a member or the group moves to another site, and a device whose group is deleted gets a note, too [see `PR #2723 <https://www.github.com/FlexMeasures/flexmeasures/pull/2723>`_ and `PR #2769 <https://www.github.com/FlexMeasures/flexmeasures/pull/2769>`_]
* When a report automation aggregates only one asset type of a device group, the group's audit log notes which members it starts with, and which enter or leave that selection as their asset type changes [see `PR #2724 <https://www.github.com/FlexMeasures/flexmeasures/pull/2724>`_]

Infrastructure / Support
-------------------------

**Data sources and the upgrade**

* A data source now belongs to the organisation it records for, where only ``user`` sources used to, so that two organisations running the same data generator under the same configuration each record under their own source, and a ``source-account`` filter also finds generated data; the upgrade couples existing sources to the organisation of the assets their data sits on [see `PR #2634 <https://www.github.com/FlexMeasures/flexmeasures/pull/2634>`_]
* Who may read a data source is now decided per source: a source is readable when it belongs to an organisation you may read, when an automation you may read computes under it, or when it recorded data on a sensor you may read, so that a source belonging to no organisation is no longer listed for everyone (reading its data still depends on the sensor, as before); the configuration a data generator stores on its source is only handed over in the first two cases, as it names the sensors the generator reads from and records on [see `PR #2584 <https://www.github.com/FlexMeasures/flexmeasures/pull/2584>`_]
* ``flexmeasures.data.utils.get_data_source``, which plugins and scripts use to make sure they have a data source, now takes the organisation that source belongs to, as ``get_or_create_source`` does; naming none asks for a source belonging to no organisation, which is what a script the host runs for everyone records under [see `PR #2613 <https://www.github.com/FlexMeasures/flexmeasures/pull/2613>`_]
* Drop the nine obsolete tables that predate the ``GenericAsset``/``Sensor`` data model, asking you to confirm first if any of them still hold data, as v0.18.0 missed two of them, and a database downgraded past that release and upgraded again kept all nine [see `PR #2475 <https://www.github.com/FlexMeasures/flexmeasures/pull/2475>`_]
* Speed up sensor data queries and free up disk space by reordering the ``timed_belief`` primary key to lead with ``sensor_id`` and dropping the indexes it makes redundant, in a migration that runs online and so needs no maintenance window (though it can take a while on a large database) [see `PR #2378 <https://www.github.com/FlexMeasures/flexmeasures/pull/2378>`_]

.. _v1.1.0-rate-limits:

**Plans and rate limits**

* The API's default rate limit is now counted per organisation rather than per user, so that all users and integrations (anything calling the API with a token) of an organisation share the one budget its plan sets; it stays at 500 requests per minute, which hosts whose organisations run several integrations may want to raise on those organisations' plans (``default_rate_limit``) or server-wide (``FLEXMEASURES_API_DEFAULT_RATE_LIMIT``) before upgrading [see `PR #2677 <https://www.github.com/FlexMeasures/flexmeasures/pull/2677>`_]
* Triggers for schedules and forecasts are now always counted per organisation, so that the ``FLEXMEASURES_API_RATE_LIMIT_KEY`` setting is deprecated and ignored; hosts who set it (or a plan's rate-limit key) to ``account+asset`` or ``user`` may want to raise the trigger rate limit of the affected plans, or ``FLEXMEASURES_API_TRIGGER_RATE_LIMIT``, before upgrading [see `PR #2679 <https://www.github.com/FlexMeasures/flexmeasures/pull/2679>`_]
* The UI's own calls to the API count against a budget per user (``FLEXMEASURES_UI_RATE_LIMIT``, 100 requests per minute by default) rather than against their organisation's, so that an integration which uses up its organisation's budget cannot lock that organisation's users out of the UI; plans do not change this budget [see `PR #2700 <https://www.github.com/FlexMeasures/flexmeasures/pull/2700>`_]
* Hosts can reset an organisation's rate limits with ``flexmeasures edit reset-rate-limit``, so that an organisation whose integration has been fixed need not wait out the rest of the window [see `PR #2680 <https://www.github.com/FlexMeasures/flexmeasures/pull/2680>`_]
* A rate limit (on a plan, or in ``FLEXMEASURES_API_DEFAULT_RATE_LIMIT`` or ``FLEXMEASURES_API_TRIGGER_RATE_LIMIT``) now holds one limit: several limits separated by semicolons used to be accepted without being documented, but are now refused, and a server with such a setting no longer starts [see `PR #2680 <https://www.github.com/FlexMeasures/flexmeasures/pull/2680>`_]
* A request refused for hitting a rate limit is logged with who made it (organisation and user), on which endpoint, against which limit and, for the trigger limit, about which asset, and the organisation's audit log records one breach per limit window, with the plan, the effective limit and how far into the window it occurred; the plan tooltip notes when play mode disables both limits [see `PR #2678 <https://www.github.com/FlexMeasures/flexmeasures/pull/2678>`_]

**Reporting and forecasting**

* ``flexmeasures add report`` saves the reporter's config on its data source by default, as the API and automations do, so that reports computed under different configs no longer share one data source; its first run after upgrading saves all of its beliefs once more, under the new data source (see :ref:`this warning <v1.1.0-add-report-warning>`) [see `PR #2764 <https://www.github.com/FlexMeasures/flexmeasures/pull/2764>`_]
* Every kind of data generator (e.g. a ``Forecaster``, ``Scheduler`` or ``Reporter``) now has its results checked and saved in the same way: all of a run's outputs are saved or none of them; a plugin's data generator that records on a sensor it was not checked against now fails with ``GeneratorWritesUncheckedSensor`` [see `PR #2689 <https://www.github.com/FlexMeasures/flexmeasures/pull/2689>`_ and `PR #2571 <https://www.github.com/FlexMeasures/flexmeasures/pull/2571>`_]
* Separate the built-in forecast computation from the saving of its results, keeping per-cycle commits and existing plugin entry points, so that a synchronous dry run creates no data sources [see `PR #2645 <https://www.github.com/FlexMeasures/flexmeasures/pull/2645>`_]
* A forecast that repeats the belief right before it is no longer stored again, like any other data; plugins that save forecasts through ``save_forecast`` can pass ``save_changed_beliefs_only=False`` to record every belief [see `PR #2688 <https://www.github.com/FlexMeasures/flexmeasures/pull/2688>`_]
* A forecast hands its trained model to the prediction in memory, and keeps it as a file only when ``model-save-dir`` is given; hosts can delete the ``flexmeasures/data/models/forecasting/artifacts/models`` folder (relative to the worker's working directory) after upgrading, where each cycle used to leave a model behind, often hundreds of MB [see `PR #2701 <https://www.github.com/FlexMeasures/flexmeasures/pull/2701>`_]
* Preparing a forecast's inputs is faster [see `PR #2640 <https://www.github.com/FlexMeasures/flexmeasures/pull/2640>`_]
* Report parameters name their belief time ``prior``, as schedule and forecast parameters do; the name ``belief_time`` is still accepted, while the ``belief_time`` of an ``input`` entry, which selects the beliefs to report on rather than stamping the report, is not renamed by this change [see `PR #2551 <https://www.github.com/FlexMeasures/flexmeasures/pull/2551>`_]

**Scheduling**

* A schedule whose commitments bind the same devices against the same baseline over the same time steps now solves them as one commitment priced on their summed prices, so that more such schedules stay a linear program, and a smaller one, while each commitment is still reported with its own costs [see `PR #2635 <https://www.github.com/FlexMeasures/flexmeasures/pull/2635>`_]
* Speed up preparing a storage schedule by validating device constraints with vectorised comparisons (from ~25 ms to ~3 ms per device); the unused helpers ``validate_constraint`` and ``sanitize_expression`` in ``flexmeasures.data.models.planning.storage`` are removed, with ``validate_constraints`` replacing them [see `PR #2641 <https://www.github.com/FlexMeasures/flexmeasures/pull/2641>`_]
* ``MetaStorageScheduler``, an internal base class that was never meant to be selected, is no longer registered and can no longer be named as a custom scheduler; name ``StorageScheduler`` instead [see `PR #2566 <https://www.github.com/FlexMeasures/flexmeasures/pull/2566>`_]
* ``flexmeasures.data.models.planning.linear_optimization`` no longer exposes pyomo's ``UnknownSolver``, which nothing in FlexMeasures used; import it from ``pyomo.environ`` instead [see `PR #2565 <https://www.github.com/FlexMeasures/flexmeasures/pull/2565>`_]

**Access and security**

* Authorization now uses named permissions, granted by user roles defined in code and checked against each resource's ACL: new ``account-reader`` and ``account-data-integrator`` roles give scoped access within the user's own organisation, the ``consultant`` role grants access only through consultancy ACLs on client organisations, and custom roles named in an ACL keep the four preexisting permissions on matching resources; the upgrade gives existing users the ``account-member`` role and provisions the narrower roles (see :ref:`this warning <v1.1.0-roles-warning>`); users with the ``account-reader`` role cannot start password recovery themselves (an organisation admin or consultant can start a reset for them), users from other organisations can no longer open a sensor page they cannot read, and the user page shows each role's description in a tooltip [see `PR #2607 <https://www.github.com/FlexMeasures/flexmeasures/pull/2607>`_ and `PR #2720 <https://www.github.com/FlexMeasures/flexmeasures/pull/2720>`_]
* Logging out now takes a POST request, so that another site cannot log users out by linking to ``/logout``; the UI's *Log out* button submits a form, and plugins that link to ``/logout`` should do the same [see `PR #2604 <https://www.github.com/FlexMeasures/flexmeasures/pull/2604>`_]
* Upgrade certifi and Werkzeug for security reasons; hosts running the Docker image should pull the new image to get certifi's corrected certificate bundle, and hosts listing an IPv6 address in ``TRUSTED_HOSTS`` should know that this version of Werkzeug rejects requests to it (see `Werkzeug issue #3312 <https://github.com/pallets/werkzeug/issues/3312>`_) [see `PR #2750 <https://www.github.com/FlexMeasures/flexmeasures/pull/2750>`_]
* Stop installing the libraries for passkey, authenticator-app and SMS sign-in, which FlexMeasures does not support, as it ships email-based two-factor authentication only; to enable the ``authenticator`` method anyway, install ``qrcode`` [see `PR #2564 <https://www.github.com/FlexMeasures/flexmeasures/pull/2564>`_]
* Durations for Flask-Security, such as ``SECURITY_TWO_FACTOR_LOGIN_VALIDITY``, can now also be given as an ISO 8601 duration (e.g. ``"P1W"``), and in weeks (e.g. ``"1 week"``) on any version of Flask-Security [see `PR #2596 <https://www.github.com/FlexMeasures/flexmeasures/pull/2596>`_]

**API and plugins**

* The endpoints supporting the UI moved from ``/api/dev`` to ``/api/ui``, where the old prefix keeps working until FlexMeasures v2 [see `PR #2578 <https://www.github.com/FlexMeasures/flexmeasures/pull/2578>`_]
* ``[DELETE] /sensors/(id)/data`` now takes ``end`` for the end of the period to delete, as ``[DELETE] /sensors/(id)/annotations`` and every other time window in the API do; ``until`` is still accepted, but deprecated [see `PR #2826 <https://www.github.com/FlexMeasures/flexmeasures/pull/2826>`_]
* ``[GET] /sensors/(id)`` now answers a sensor which does not exist with a 404 rather than a 422, as the asset endpoints do, so that a client can tell a sensor which is gone apart from a request it got wrong [see `PR #2650 <https://www.github.com/FlexMeasures/flexmeasures/pull/2650>`_]
* Add ``FLEXMEASURES_DEPRECATION_AND_SUNSET`` so hosts can configure deprecation and sunset dates and information links per deprecated API version [see `PR #2362 <https://www.github.com/FlexMeasures/flexmeasures/pull/2362>`_]
* Remove the last state-of-charge bookkeeping that served the sunset API versions 1 and 2 [see `PR #2665 <https://www.github.com/FlexMeasures/flexmeasures/pull/2665>`_]
* Settings that a plugin declares in its ``__settings__`` can now be set as environment variables, next to the config file (which still wins), and can declare a ``default`` to fall back to; a missing setting is reported with whether such a default applies [see `PR #2501 <https://www.github.com/FlexMeasures/flexmeasures/pull/2501>`_]
* ``asset.sensors``, and the other lists of related objects that had no order of their own (such as ``account.users`` or ``asset.child_assets``), now list them in order of creation (by id), so that code which takes one by position gets the same one on every database [see `PR #2637 <https://www.github.com/FlexMeasures/flexmeasures/pull/2637>`_]

**Performance**

* Speed up saving beliefs that overlap stored data, such as a re-computed schedule or re-posted measurements, which cuts saving a week of 15-minute beliefs from ~5 s to ~10 ms [see `PR #2639 <https://www.github.com/FlexMeasures/flexmeasures/pull/2639>`_]
* Look up which data sources recorded for which sensors from a small summary table instead of scanning the beliefs table [see `PR #2382 <https://www.github.com/FlexMeasures/flexmeasures/pull/2382>`_]
* The asset page no longer slows down with the amount of data a sensor holds while working out how up to date each of its sensors is [see `PR #2463 <https://www.github.com/FlexMeasures/flexmeasures/pull/2463>`_]
* Speed up ``GET /api/v3_0/assets`` on large catalogs, where the number of database queries grew with the number of assets returned [see `PR #2515 <https://www.github.com/FlexMeasures/flexmeasures/pull/2515>`_]
* On an asset with charge points, the Default chart no longer loads the charging-session sensors it doesn't draw, and the Charge Points chart loads only the sensors it draws [see `PR #2790 <https://www.github.com/FlexMeasures/flexmeasures/pull/2790>`_]
* Speed up loading chart data for an asset with many sensors, by no longer repeating two queries for each sensor [see `PR #2759 <https://www.github.com/FlexMeasures/flexmeasures/pull/2759>`_]
* Speed up container startup and app boot, by installing FlexMeasures as a regular (non-editable) package in the Docker image, by letting ``gunicorn`` load the app once before forking its workers (in the Docker image and in the ``docker-compose.yml`` dev stack), by skipping a repeated database round trip at boot, and by deferring the ``altair`` import until a chart is drawn [see `PR #2512 <https://www.github.com/FlexMeasures/flexmeasures/pull/2512>`_, `PR #2757 <https://www.github.com/FlexMeasures/flexmeasures/pull/2757>`_ and `PR #2811 <https://www.github.com/FlexMeasures/flexmeasures/pull/2811>`_]
* Find the built-in schedulers, reporters and forecasters from an explicit list, instead of importing every module under ``flexmeasures.data.models`` at start-up, which shortens the boot time of every process and keeps an unrelated broken module from stopping the app; plugins keep being discovered as before [see `PR #2566 <https://www.github.com/FlexMeasures/flexmeasures/pull/2566>`_]
* Import pyomo, LightGBM and the Sentry helpers only when they are used, cutting about 0.35 s off the boot time of every process [see `PR #2565 <https://www.github.com/FlexMeasures/flexmeasures/pull/2565>`_]
* Speed up app boot by ~1 s by replacing the ``inflect`` dependency with the lighter ``inflection`` package; API error messages that list several values no longer place a comma before the final "and" or "or" [see `PR #2514 <https://www.github.com/FlexMeasures/flexmeasures/pull/2514>`_]

**Hosting and dependencies**

* Job workers now also log RQ's own messages, such as when each job starts and how it ended, naming each job by its ID [see `PR #2811 <https://www.github.com/FlexMeasures/flexmeasures/pull/2811>`_]
* The UI can work without internet access: the Docker image serves the UI's JavaScript and CSS libraries itself, and a pip-installed FlexMeasures fetches them in the background once it serves its first request, also after an upgrade bumps one of them, while files not fetched (yet) are loaded from CDNs, checked against their hashes (set ``FLEXMEASURES_FETCH_UI_LIBRARIES`` to ``False`` to switch fetching off, and see :ref:`install-ui-libraries` to fetch them by hand); the ``FLEXMEASURES_JS_VERSIONS`` setting now only lists the versions a host wants to differ, optionally with the hashes of their files, so plugins reading it should read the ``js_versions`` template variable instead [see `PR #2711 <https://www.github.com/FlexMeasures/flexmeasures/pull/2711>`_, `PR #2746 <https://www.github.com/FlexMeasures/flexmeasures/pull/2746>`_ and `PR #2747 <https://www.github.com/FlexMeasures/flexmeasures/pull/2747>`_]
* Support SQLAlchemy 2.1 and upgrade dependencies, including timely-beliefs 4.4 and Flask-Security-Too 5.9; a ``SQLALCHEMY_DATABASE_URI`` that names no driver (``postgresql://``) now connects through psycopg 3, so to keep using psycopg2, name it (``postgresql+psycopg2://``), while ``flexmeasures db-ops dump`` and ``restore`` now also work with a URI that names a driver [see `PR #2596 <https://www.github.com/FlexMeasures/flexmeasures/pull/2596>`_, `PR #2601 <https://www.github.com/FlexMeasures/flexmeasures/pull/2601>`_ and `PR #2808 <https://www.github.com/FlexMeasures/flexmeasures/pull/2808>`_]
* Upgrade Vega, which draws the UI's charts, from 5.22.1 to 5.33.1 [see `PR #2743 <https://www.github.com/FlexMeasures/flexmeasures/pull/2743>`_]
* Upgrade DataTables, which draws the UI's lists, from 1.10.22 to 1.13.11 [see `PR #2744 <https://www.github.com/FlexMeasures/flexmeasures/pull/2744>`_]
* Shrink the Docker image by excluding dev-only dependencies, pruning the ``docs`` and ``examples`` bundled by ``sktime``/``scikit-base``, stripping the symbol tables of compiled extensions, and dropping the ``forecast`` dependency extra of ``timely-beliefs``, whose ``sktime``-based belief formation FlexMeasures never used [see `PR #2438 <https://www.github.com/FlexMeasures/flexmeasures/pull/2438>`_, `PR #2439 <https://www.github.com/FlexMeasures/flexmeasures/pull/2439>`_ and `PR #2440 <https://www.github.com/FlexMeasures/flexmeasures/pull/2440>`_]
* Require an exact ``uv`` version (``0.12.7``) via ``[tool.uv].required-version``, which keeps ``uv.lock`` changes reproducible, but means that anyone running ``uv`` in a FlexMeasures checkout, plugin developers and self-hosters included, needs that same version [see `PR #2451 <https://www.github.com/FlexMeasures/flexmeasures/pull/2451>`_]
* A CLI command called with an invalid option value now logs one error line, so that a cron job which captures only the log file still records why the command failed [see `PR #2544 <https://www.github.com/FlexMeasures/flexmeasures/pull/2544>`_]

**Development and documentation**

* Speed up the test suite two to three times; plugins that reuse the ``setup_accounts``, ``setup_roles_users`` and similar fixtures should know that these now commit their data, and that the schema is created once per test session [see `PR #2638 <https://www.github.com/FlexMeasures/flexmeasures/pull/2638>`_]
* The UI's JavaScript modules can now be tested, by running them in a headless browser from pytest, without adding a Node.js toolchain [see `PR #2435 <https://www.github.com/FlexMeasures/flexmeasures/pull/2435>`_]
* Test much more of the UI's JavaScript, moving the asset tree's layout and the flex-context editor's logic out of their templates into modules [see `PR #2574 <https://www.github.com/FlexMeasures/flexmeasures/pull/2574>`_]
* A test now holds new API and CLI field names to kebab-case, including the parameters and body properties named in the published OpenAPI specs, listing the names that predate the convention so that the list can only shrink [see `PR #2547 <https://www.github.com/FlexMeasures/flexmeasures/pull/2547>`_ and `PR #2826 <https://www.github.com/FlexMeasures/flexmeasures/pull/2826>`_]
* ``uv run poe clean-db`` now hands the database it creates to the ``--db-user``, so that setting up a development database also works on PostgreSQL 15 and newer [see `PR #2590 <https://www.github.com/FlexMeasures/flexmeasures/pull/2590>`_]
* The developer and hosting docs now say plainly that the Cbc solver is a system dependency, needed for the tests and for Cbc-based scheduling, and give the command to install it on Debian/Ubuntu, Fedora and macOS [see `PR #2597 <https://www.github.com/FlexMeasures/flexmeasures/pull/2597>`_]
* Add a concepts page on data pipelining, which describes in one place how time-series data is referenced (sensor references, source filters, fallback values), cleaned on the way in and bounded on the way out [see `PR #2721 <https://www.github.com/FlexMeasures/flexmeasures/pull/2721>`_]
* The README and docs index describe FlexMeasures as a scheduling and optimization engine, rather than as a whole EMS [see `PR #2751 <https://www.github.com/FlexMeasures/flexmeasures/pull/2751>`_]

Bugfixes
-----------

**Automations**

* Offset chains, as in an automation's window or ``flexmeasures add report --start-offset``, now count days as calendar days across a DST transition, so that a window no longer collapses or skips a day when run in the hour around midnight on such a weekend, and ``HB`` and ``DB`` no longer raise an error in the repeated hour or in a DST gap [see `PR #2771 <https://www.github.com/FlexMeasures/flexmeasures/pull/2771>`_]

**Data sources and sensor data**

* Two identical scheduling requests arriving at the same moment no longer create two data sources for one scheduler configuration, which made every later schedule under it fail; such requests now share one job, and a deployment that already has such duplicates schedules again [see `PR #2612 <https://www.github.com/FlexMeasures/flexmeasures/pull/2612>`_]
* Where several data sources report the same event, which one a search keeps is now decided the same way every time: a source version only counts against other versions of that source, and a caller that lists its sources gets the order it asked for [see `PR #2494 <https://www.github.com/FlexMeasures/flexmeasures/pull/2494>`_]
* Saving several beliefs about the same event at once no longer drops a belief whose value changes back to an earlier one; ``flexmeasures edit resample-data`` lost such beliefs for good [see `PR #2687 <https://www.github.com/FlexMeasures/flexmeasures/pull/2687>`_]
* Posting or uploading sensor data with a ``prior`` beyond the year 2262 is refused with an explanation, where it used to fail with a server error [see `PR #2735 <https://www.github.com/FlexMeasures/flexmeasures/pull/2735>`_]
* ``GenericAsset.set_attribute`` and ``Sensor.set_attribute``, which plugins and scripts use, now create an attribute that does not exist yet, instead of silently ignoring it [see `PR #2649 <https://www.github.com/FlexMeasures/flexmeasures/pull/2649>`_]
* A sensor reference in a flex-model or flex-context now refuses a key it does not take, naming the nearest key it does take, where it used to read past it, so that a source filter written in the singular (``source: 42`` rather than ``sources: [42]``) silently did not filter; a stored flex config carrying such a key starts failing, which is how it stops being ignored, and `Notation <https://flexmeasures.readthedocs.io/latest/api/notation.html>`_ sets out which spelling belongs where [see `PR #2656 <https://www.github.com/FlexMeasures/flexmeasures/pull/2656>`_]
* Deleting a sensor now unsets it in the flex-model and flex-context references to it that carry a default, bounds or source filters, which used to keep pointing at the deleted sensor; until a new sensor is picked, schedules use the reference's default as a fixed value, or, without a default, ignore the field, so that an ancestor asset's value for it applies, and the UI marks such fields and lists them when you delete a sensor [see `PR #2726 <https://www.github.com/FlexMeasures/flexmeasures/pull/2726>`_, `PR #2767 <https://www.github.com/FlexMeasures/flexmeasures/pull/2767>`_ and `PR #2783 <https://www.github.com/FlexMeasures/flexmeasures/pull/2783>`_]

**Reporting and forecasting**

* An ``AggregatorReporter`` input that holds more than one belief about an event, such as one read with ``most-recent-beliefs-only: false``, is now refused with a message naming the sensor and the event, where it used to fail with a ``KeyError`` [see `PR #2741 <https://www.github.com/FlexMeasures/flexmeasures/pull/2741>`_]
* A ``PandasReporter`` with ``droplevels`` no longer fails with ``BeliefDataframe has more than one row per event`` when several data sources reported the same input event, as happens for a while when a job reporting on a rolling window gets a new data source; it keeps one belief per event, unless an input sets ``one_deterministic_belief_per_event`` to ``false`` [see `PR #2595 <https://www.github.com/FlexMeasures/flexmeasures/pull/2595>`_]
* The results of reporting and scheduling jobs now list, per output sensor, the beliefs computed and those recorded, so that a rerun which only repeats what is on record reads as having recorded nothing, rather than as having computed nothing; a schedule's ``num-beliefs`` still totals the beliefs computed, now also on a CLI dry run [see `PR #2689 <https://www.github.com/FlexMeasures/flexmeasures/pull/2689>`_, `PR #2571 <https://www.github.com/FlexMeasures/flexmeasures/pull/2571>`_ and `PR #2822 <https://www.github.com/FlexMeasures/flexmeasures/pull/2822>`_]
* A forecaster registered by a plugin no longer needs to save its forecasts itself, but can return them instead: ``flexmeasures add forecasts`` now saves them, where it used to drop them while reporting them as created [see `PR #2689 <https://www.github.com/FlexMeasures/flexmeasures/pull/2689>`_ and `PR #2571 <https://www.github.com/FlexMeasures/flexmeasures/pull/2571>`_]
* Running the same forecast twice from the same start no longer fails on the beliefs it already recorded [see `PR #2688 <https://www.github.com/FlexMeasures/flexmeasures/pull/2688>`_]
* Whether a forecaster takes a regressor's belief as realized now follows the knowledge horizon of the regressor's sensor, as in timely-beliefs, so that the past readings of an instantaneous regressor (such as a thermometer read on the hour) and day-ahead prices (beliefs about future periods, which count as realized once the auction has cleared) are no longer kept from the model [see `PR #2692 <https://www.github.com/FlexMeasures/flexmeasures/pull/2692>`_]
* A forecaster's ``missing-threshold`` no longer lets through more missing data than it allows, where data missing every other row counted as complete, and forecasting with a regressor recorded instantaneously no longer fails on a division by zero [see `PR #2640 <https://www.github.com/FlexMeasures/flexmeasures/pull/2640>`_]
* A forecaster given two or more past regressors, or two or more future regressors, no longer trains on each of them several times over [see `PR #2560 <https://www.github.com/FlexMeasures/flexmeasures/pull/2560>`_]

**Scheduling**

* Scheduling workers no longer print the HiGHS solver's banner and log to the console, unless ``LOGGING_LEVEL`` is ``DEBUG``, and setting ``output_flag`` in ``FLEXMEASURES_LP_SOLVER_OPTIONS`` now also suppresses the banner; with ``appsi_highs`` (or another Pyomo appsi solver), the solver's output no longer passes through FlexMeasures' log handlers, where it could hang a worker, but goes to stdout only, so it no longer reaches the log file [see `PR #2794 <https://www.github.com/FlexMeasures/flexmeasures/pull/2794>`_ and `PR #2807 <https://www.github.com/FlexMeasures/flexmeasures/pull/2807>`_]
* A schedule with several commitments, one of which pays more for deviating downwards than it costs to deviate upwards, no longer comes back as infeasible or unbounded, as each commitment's prices are now checked on their own rather than added together [see `PR #2631 <https://www.github.com/FlexMeasures/flexmeasures/pull/2631>`_]
* With the ``highspy`` solver, a converter coupling several commodities (such as a CHP) on a site where any device has an operation mode is no longer capped at one unit of its normalised flow, which made a must-run converter infeasible and silently capped a flexible one [see `PR #2606 <https://www.github.com/FlexMeasures/flexmeasures/pull/2606>`_]
* A new commitment's prices now default to the currency of the price sensors in the flex-context, where they fell back to EUR unless a fixed price was set [see `PR #2574 <https://www.github.com/FlexMeasures/flexmeasures/pull/2574>`_]
* ``flexmeasures add schedule --dry-run`` combined with ``--as-job`` is now rejected, where the flag used to be dropped and the queued job saved its schedule anyway, and a dry run says how many beliefs it would have saved and which events they cover [see `PR #2483 <https://www.github.com/FlexMeasures/flexmeasures/pull/2483>`_]

**UI**

* Remember the selected graph date range when navigating between sensors and assets, including when using fast charts or cached data [see `PR #2774 <https://www.github.com/FlexMeasures/flexmeasures/pull/2774>`_]
* Keep the current-time bar visible during sensor chart playback when no data is visible yet [see `PR #2722 <https://www.github.com/FlexMeasures/flexmeasures/pull/2722>`_]
* The sensor upload form now reports whether a queued upload succeeded, and a refused replacement of existing values is explained rather than shown as a database error [see `PR #2722 <https://www.github.com/FlexMeasures/flexmeasures/pull/2722>`_]
* In every chart, a hovered or pinned annotation is highlighted in the secondary colour and shift-click pins several annotations at once, annotation text is shown in near-black again for readability, and instantaneous annotations can be hovered and pinned in Vega-Lite charts, too [see `PR #2570 <https://www.github.com/FlexMeasures/flexmeasures/pull/2570>`_]
* A chart of a sensor with a single data point in view, such as a daily sensor of which only one day was recorded, drew that point as a bar spanning most of the chart; a bar now covers exactly the event it reports [see `PR #2511 <https://www.github.com/FlexMeasures/flexmeasures/pull/2511>`_]
* Saving an asset chart as PNG or SVG no longer draws the legend over the graph when it lists many sensors, and the exported image spells out the sensor names that the on-screen legend abbreviates [see `PR #2517 <https://www.github.com/FlexMeasures/flexmeasures/pull/2517>`_]
* Chart requests for a sensor or an asset now accept only the names of chart types, and building a chart no longer changes the chart settings that later charts start from, such as a heatmap moving the legend of later charts to the right [see `PR #2801 <https://www.github.com/FlexMeasures/flexmeasures/pull/2801>`_]
* The flex-config and graph dialogues now say so when a configuration refers to a sensor which no longer exists, where they used to show it as a sensor with an undefined name and unit: each dialogue names the dangling reference and lets you remove it, and an asset's status page no longer fails to load over a flex-context field whose sensor is gone [see `PR #2650 <https://www.github.com/FlexMeasures/flexmeasures/pull/2650>`_]
* An asset's status page showed only some of the sensors it reported on, in an order that changed between reloads, and it reported on fixed quantities from the flex-context, which have no data to be up to date with [see `PR #2489 <https://www.github.com/FlexMeasures/flexmeasures/pull/2489>`_]
* The asset status page no longer reports "no data recorded" for a sensor recorded by a source type it did not know about (such as the ``CLI script`` source of ``flexmeasures add beliefs``), shows a red light for data that is not knowable yet only for sources expected to deliver future data (such as forecasters and schedulers), no longer claims that a sensor listed because the flex-context or graphs refer to it belongs to the asset, and explains its traffic lights on hover again [see `PR #2474 <https://www.github.com/FlexMeasures/flexmeasures/pull/2474>`_]
* A KPI on the asset page no longer counts an event once per data source that reported it, which could make a total come out higher than any source reported [see `PR #2472 <https://www.github.com/FlexMeasures/flexmeasures/pull/2472>`_]
* The time range sent when loading an asset's KPIs was off by the viewer's UTC offset, so KPIs could cover the wrong days [see `PR #2435 <https://www.github.com/FlexMeasures/flexmeasures/pull/2435>`_]
* Asset type groups on the asset pages now read ``PVs``, ``EVs``, ``CHPs`` and ``Factories``, rather than ``PVS``, ``EVS``, ``CHPS`` and ``Factorys`` [see `PR #2514 <https://www.github.com/FlexMeasures/flexmeasures/pull/2514>`_]
* Show dates in the organisation audit log in the same local format as the asset and user audit logs, with the full date and time on hover [see `PR #2664 <https://www.github.com/FlexMeasures/flexmeasures/pull/2664>`_]
* Organisation audit logs now show only changed fields with their previous and new values, and user role and active-status changes identify the affected user [see `PR #2522 <https://www.github.com/FlexMeasures/flexmeasures/pull/2522>`_]
* Creating an organisation now records the action in its audit log, whether it is created in the UI, through the API or from the CLI [see `PR #2580 <https://www.github.com/FlexMeasures/flexmeasures/pull/2580>`_]
* A chart row that combined a sensor with a fixed value from the flex-model or flex-context, such as ``soc-min``, drew the sensor's data with sloped lines between events, as if the sensor were instantaneous, instead of as steps [see `PR #2356 <https://www.github.com/FlexMeasures/flexmeasures/pull/2356>`_]

**Access and security**

* Allow consultants to create assets in client organisations, and reject attempts to change an asset's organisation through the API [see `PR #2786 <https://www.github.com/FlexMeasures/flexmeasures/pull/2786>`_ and `PR #2825 <https://www.github.com/FlexMeasures/flexmeasures/pull/2825>`_]
* A page failing on an unexpected error now shows the error page, where browsers behind a proxy reported a broken or insecure connection instead, and such an error no longer reveals the database query that failed [see `PR #2596 <https://www.github.com/FlexMeasures/flexmeasures/pull/2596>`_]

**API, CLI and jobs**

* ``[GET] /sensors`` lists sensors in order of their ID, where the order used to be up to the database [see `PR #2756 <https://www.github.com/FlexMeasures/flexmeasures/pull/2756>`_]
* ``GET /api/v3_0/assets`` without a sort parameter no longer skips assets when paging [see `PR #2583 <https://www.github.com/FlexMeasures/flexmeasures/pull/2583>`_]
* ``GET /api/v3_0/assets/(id)/jobs`` now reports its Redis connection error as ``redis-connection-err`` rather than ``redis_connection_err``, as the automation endpoints do [see `PR #2545 <https://www.github.com/FlexMeasures/flexmeasures/pull/2545>`_]
* A failed job now says why in the same way on every queue, in the API, the CLI and the asset page's jobs table: a failed forecasting job no longer reads ``dict: {...}`` and now shows its timeout hint, and a failed report or plugin automation no longer reads ``str: ...`` [see `PR #2698 <https://www.github.com/FlexMeasures/flexmeasures/pull/2698>`_]
* Fix ``flexmeasures show beliefs`` using the timezone of the first sensor instead of the one given with ``--timezone``; by default, the CSV file now has its timestamps in the timezone of the first sensor with data, with a UTC offset, instead of in UTC without an offset [see `PR #2695 <https://www.github.com/FlexMeasures/flexmeasures/pull/2695>`_ and `PR #2793 <https://www.github.com/FlexMeasures/flexmeasures/pull/2793>`_]
* Database migration command errors now appear in CLI output, including the error when multiple Alembic heads exist [see `PR #2607 <https://www.github.com/FlexMeasures/flexmeasures/pull/2607>`_]
* A URL under ``/api`` that matches no route, or a request with a method the route does not take, is now answered with a JSON ``404`` or ``405``, also for requests without a JSON content type, instead of the HTML error page [see `PR #2618 <https://www.github.com/FlexMeasures/flexmeasures/pull/2618>`_]
* Several FlexMeasures processes starting at once right after a database migration, such as the web server's workers and a CLI command, no longer fail to start because each tried to create the same starter templates [see `PR #2600 <https://www.github.com/FlexMeasures/flexmeasures/pull/2600>`_]

**Hosting**

* In the Docker image, ``pip install`` (which the docs and the compose stack use to add plugins) now installs where FlexMeasures can import it [see `PR #2811 <https://www.github.com/FlexMeasures/flexmeasures/pull/2811>`_]
* Fix local documentation builds and stop immediately when a build step fails [see `PR #2827 <https://www.github.com/FlexMeasures/flexmeasures/pull/2827>`_]
* Fix belief deletion and the solar, process and reporting tutorial runners so they work with current data sources and SQLAlchemy [see `PR #2831 <https://www.github.com/FlexMeasures/flexmeasures/pull/2831>`_]





Automations, in detail
-----------------------
Automations arrived over several pull requests. This is what each of them contributed.

* The first roundtrip, for forecasts: an automation defined per asset, with new CLI commands (``flexmeasures add|edit|delete automation``), a dispatcher (``flexmeasures jobs run-automations``), a UI page and read endpoints (``[GET] /assets/(id)/automations``). Each automation interprets its recurrence in its own timezone, and runs missed while the runner was down are caught up once, coalesced into one current forecast. An automation's details link to the sensors it reads from and writes to, a sensor's page lists the automations feeding it, and deleting a sensor warns about the automations that use it. Jobs now also record whether they were created via the CLI, the API or an automation [see `PR #2290 <https://www.github.com/FlexMeasures/flexmeasures/pull/2290>`_, `PR #2396 <https://www.github.com/FlexMeasures/flexmeasures/pull/2396>`_, `PR #2582 <https://www.github.com/FlexMeasures/flexmeasures/pull/2582>`_, `PR #2593 <https://www.github.com/FlexMeasures/flexmeasures/pull/2593>`_ and `PR #2628 <https://www.github.com/FlexMeasures/flexmeasures/pull/2628>`_]
* Schedules as well as forecasts: a schedule automation stores what the schedule trigger endpoint accepts, and schedules from each run's own time [see `PR #2293 <https://www.github.com/FlexMeasures/flexmeasures/pull/2293>`_]
* A scheduler's data source now also records the flex config the scheduler computed under, so a schedule can be traced back to the configuration that produced it, and a schedule automation points at such a data source, the way a forecast automation points at its forecaster's [see `PR #2464 <https://www.github.com/FlexMeasures/flexmeasures/pull/2464>`_]
* A single automation can now be run on demand, from the CLI (``flexmeasures jobs run-automation``), the API (``POST /assets/<id>/automations/<automation-id>/trigger``) and the asset's *Automations* page (a *Run now* button), for instance to try out a new automation, to re-run one after fixing what made it fail, or to refresh its results after late input data arrived [see `PR #2460 <https://www.github.com/FlexMeasures/flexmeasures/pull/2460>`_]
* Automations can be created, edited and deleted in the UI and through new API endpoints (``[POST|PATCH|DELETE] /assets/(id)/automations``), by whoever may add data under the asset, with their recurrence expressed in a selectable IANA timezone, and only involving sensors they can access themselves (read access to the sensors an automation reads, and permission to record data on the sensors it writes to). The *Automations* page shows when each active automation is due to run next, as a clock time in the automation's own timezone, which is also available as ``next-run`` on the automations API endpoints. Each row's *Run now*, *Edit*, *Copy*, *Activate*/*Deactivate* and *Delete* controls are collected into a single *Actions* menu beside *Details*, and *Copy* opens the creation form filled in from that automation, leaving the copy inactive [see `PR #2294 <https://www.github.com/FlexMeasures/flexmeasures/pull/2294>`_, `PR #2563 <https://www.github.com/FlexMeasures/flexmeasures/pull/2563>`_, `PR #2591 <https://www.github.com/FlexMeasures/flexmeasures/pull/2591>`_ and `PR #2647 <https://www.github.com/FlexMeasures/flexmeasures/pull/2647>`_]
* An automation's output sensors are checked against its creator's permissions when the automation is created, and the schedules it computes are held to exactly those sensors: a scheduler that returns results for any other sensor is refused, rather than recording on a sensor that was only ever checked for read access [see `PR #2536 <https://www.github.com/FlexMeasures/flexmeasures/pull/2536>`_]
* A forecast automation's cycle jobs can likewise only record on the sensors the automation was checked against, as the jobs of schedule, report and plugin automations already could [see `PR #2699 <https://www.github.com/FlexMeasures/flexmeasures/pull/2699>`_]
* Reports as well as forecasts and schedules: a report automation stores report parameters, with its reporter and the reporter's configuration on a data source, and reports on a period resolved afresh on each run, either from ``start-offset`` and ``end-offset`` applied to the run time in the automation's timezone, or since the last successful report ended, while a fixed ``start`` or ``end`` is refused; a report job records only on the sensors the automation was checked against [see `PR #2297 <https://www.github.com/FlexMeasures/flexmeasures/pull/2297>`_]
* Every automation times its runs the same way: a fixed ``start``, ``end`` or ``prior`` in its parameters is refused, as every run would share that moment, and two of ``start-offset``, ``end-offset`` and ``duration`` describe the period each run covers instead, with the offsets applied to the time the run was due on the automation's own clock, so that, for instance, a schedule automation can plan the whole of the next day [see `PR #2551 <https://www.github.com/FlexMeasures/flexmeasures/pull/2551>`_]
* Look up automations from the command line with ``flexmeasures show automations``, which lists them all (inactive ones included) with the IDs that the edit, delete and run commands expect, and, with ``--id``, shows a single automation's recurrence, cursor, parameters and the sensors it reads from and writes to [see `PR #2533 <https://www.github.com/FlexMeasures/flexmeasures/pull/2533>`_]
* The *Automations* page lists the automations of the assets below an asset too, says when each automation runs next, keeps itself up to date, and shows the configuration of an automation's data source, which the *New automation* form now also lets you set [see `PR #2554 <https://www.github.com/FlexMeasures/flexmeasures/pull/2554>`_, `PR #2299 <https://www.github.com/FlexMeasures/flexmeasures/pull/2299>`_ and `PR #2584 <https://www.github.com/FlexMeasures/flexmeasures/pull/2584>`_]
* Automations now keep a durable record of every scheduled run, so a forecast or schedule run which failed before queueing any work is simply picked up again, while one which failed halfway only queues the jobs it still owes; an automation's details show, per run, what it queued, how many attempts that took, and how its jobs ended [see `PR #2457 <https://www.github.com/FlexMeasures/flexmeasures/pull/2457>`_, `PR #2657 <https://www.github.com/FlexMeasures/flexmeasures/pull/2657>`_ and `PR #2670 <https://www.github.com/FlexMeasures/flexmeasures/pull/2670>`_]
* Copying an asset now copies the automations on it and on its descendant assets as well, pointing them at the copied sensors and leaving them switched off, so they can be checked before they start running; an automation that cannot be copied safely is skipped and reported, rather than holding up the copy [see `PR #2531 <https://www.github.com/FlexMeasures/flexmeasures/pull/2531>`_]
* Plugins can register automation types with their own validated configuration, parameters and worker queue, with data provenance and sensor authorization. A plugin job's result is kept for as long as results on its own queue are kept, and reports the number of beliefs it saved [see `PR #2553 <https://www.github.com/FlexMeasures/flexmeasures/pull/2553>`_ and `PR #2644 <https://www.github.com/FlexMeasures/flexmeasures/pull/2644>`_]


v1.0.2 | November 5, 2026
============================

Bugfixes
-----------
* An asset's KPIs can only name sensors the user may read, when the asset is created or edited, and showing an asset's KPIs leaves out any sensor the user may not read [see `GHSA-xcvm-r33m-77v5 <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-xcvm-r33m-77v5>`_]
* Deleting an asset and resetting a password in the UI now go through the API, which checks permissions, where any logged-in user could delete any asset with its data by opening a link; the sensor page, the user audit log page and the page listing an organisation's assets now check access, too [see `GHSA-vmgf-59hm-j9m7 <https://github.com/FlexMeasures/flexmeasures/security/advisories/GHSA-vmgf-59hm-j9m7>`_ and `PR #2791 <https://www.github.com/FlexMeasures/flexmeasures/pull/2791>`_]


v1.0.1 | September 9, 2026
============================

Infrastructure / Support
-------------------------
* Train and predict a forecaster's per-horizon models side by side rather than one after another, which cuts the training time of a long forecast horizon several-fold while leaving the forecasts themselves unchanged [see `PR #2479 <https://www.github.com/FlexMeasures/flexmeasures/pull/2479>`_]

Bugfixes
-----------
* Avoid crashing on startup when the database is stamped with an Alembic revision unknown to this FlexMeasures checkout [see `PR #2465 <https://www.github.com/FlexMeasures/flexmeasures/pull/2465>`_]
* Upgrading a database old enough to still carry the pre-``GenericAsset``/``Sensor`` tables now works, where the v0.18.0 migration that removes them crashed twice over: once while checking whether those tables hold data, as soon as one of them held more than a single row, and once while dropping them, because it dropped each table before the ones referencing it [see `PR #2475 <https://www.github.com/FlexMeasures/flexmeasures/pull/2475>`_]
* Sensor data ingestion now preserves ``null`` gaps when converting posted values to the sensor's unit, instead of failing the request [see `PR #2461 <https://www.github.com/FlexMeasures/flexmeasures/pull/2461>`_]
* Schedules saved to the flex-context's ``aggregate-consumption`` sensor had their sign flipped, showing production where consumption was scheduled and vice versa, because the sign convention implied by the field name was never recorded on the sensor [see `PR #2499 <https://www.github.com/FlexMeasures/flexmeasures/pull/2499>`_]
* Triggering a schedule no longer fails with a server error when a device's output sensor is referenced by ID rather than by a sensor the scheduler already resolved [see `PR #2507 <https://www.github.com/FlexMeasures/flexmeasures/pull/2507>`_]
* Asking the API for sensor data, a chart or a schedule at a resolution that spans no time (such as ``PT0S``), or at a negative one, now gets the same clear rejection as any other unsupported resolution, instead of a server error or a silently empty result [see `PR #2502 <https://www.github.com/FlexMeasures/flexmeasures/pull/2502>`_]
* ``flexmeasures jobs run-job`` ran each job twice, and always as if it were a scheduling job, which lost the queue-specific reporting of why a job failed [see `PR #2480 <https://www.github.com/FlexMeasures/flexmeasures/pull/2480>`_]
* A plugin listed in ``FLEXMEASURES_PLUGINS`` by name is now imported by name, instead of being loaded from a folder of that name in the working directory (which is easily the case when starting FlexMeasures from the plugin's own repository), where it appeared to load but its routes and CLI commands went missing; spell out a path (e.g. ``./my_plugin``) to load such a folder on purpose, and such a path that does not exist is now reported as missing rather than quietly resolved as a package name [see `PR #2419 <https://www.github.com/FlexMeasures/flexmeasures/pull/2419>`_]
* The "module not installed" error for an unresolved ``FLEXMEASURES_PLUGINS`` entry now hints at the expected comma-separated format, which helps people who accidentally use an incorrect format like a JSON-array [see `PR #2473 <https://www.github.com/FlexMeasures/flexmeasures/pull/2473>`_]
* KPIs on the asset page counted one day more than the selected time range [see `PR #2434 <https://www.github.com/FlexMeasures/flexmeasures/pull/2434>`_]
* KPIs on the asset page now total the values the chart beside them draws, counting each event under the day it starts in: a sensor reported by several sources counted only one of them, and a revised value was counted on top of the value it revised [see `PR #2434 <https://www.github.com/FlexMeasures/flexmeasures/pull/2434>`_]
* A forecaster that is told both where to start training and how much history to train on now trains on whichever of the two asks for less data, rather than training back to the start date: ``train-start`` says where training may begin, and ``train-period`` says how much history to use [see `PR #2482 <https://www.github.com/FlexMeasures/flexmeasures/pull/2482>`_]
* ``max-training-period`` said the same thing as ``train-period``, so the two are now one setting, and the former is a deprecated alias that hosts should stop using [see `PR #2482 <https://www.github.com/FlexMeasures/flexmeasures/pull/2482>`_]



v1.0.0 | August 25, 2026
============================

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/v100-commercial-industrial-sites/>`_.

.. warning:: As of this release we standardize asynchronous job responses to use the ``job`` field and return HTTP ``202 Accepted`` while a background job is queued or running. See :ref:`api_background_jobs` for the response format and polling flow. Legacy response fields such as ``schedule`` and ``forecast`` will be deprecated; clients should migrate to ``job`` (see the Infrastructure / Support section below for migration details). To receive legacy job behaviour (e.g. for older clients), hosts can use :ref:`legacy-job-client-config`.

.. warning:: Upgrading to this version requires running ``flexmeasures db upgrade`` (you can create a backup first with ``flexmeasures db-ops dump``).

.. warning:: The built-in storage fallback scheduler has been retired: an infeasible storage problem now fails with its failure reason instead of silently saving a fallback schedule.
             We expect a fallback to be needed much less than before: in practice, it was mostly infeasible SoC minima and maxima that triggered it, and those preferences are now relaxed by default,
             so the main ``StorageScheduler`` gets you as close as possible to your SoC constraints, while still taking into account everything else it is equipped to handle.
             Statements of physics, on the other hand, are now consistently hard constraints (see the capacity warning below);
             where those contradict each other, no schedule (fallback or otherwise) could have been executed anyway,
             so the scheduling job now fails with the reason instead of hiding the contradiction behind a fallback schedule that ignored it.
             The retired fallback scheduler had been kept rather basic and short-sighted in comparison.
             Plugins importing ``StorageFallbackScheduler``, ``fallback_charging_policy`` or ``idle_after_reaching_target`` must drop these imports;
             ``FLEXMEASURES_FALLBACK_REDIRECT`` is now only relevant for custom schedulers that define a fallback scheduler of their own.

.. warning:: The device ``consumption-capacity`` and ``production-capacity`` are now hard constraints, unless you relax them by name.
             They are no longer covered by ``relax-constraints``, which we have recommended setting to ``True`` since v0.27.0.
             For most schedules this is a fix rather than a change: a directional device capacity often states what a device physically cannot do (a heat pump cannot produce), and such a statement should not be breachable at a price.
             If you use these fields as economic limits that the scheduler may exceed at a cost, set ``relax-capacity-constraints`` to ``True`` in your ``flex-context``, or price the breach yourself through ``consumption-breach-price`` and/or ``production-breach-price``.

New features
-------------

* ``flexmeasures show data-sources`` now shows which organisation a data source belongs to, and can list the sensors holding data recorded by a given source [see `PR #2401 <https://www.github.com/FlexMeasures/flexmeasures/pull/2401>`_]
* The flex-context can now define multiple commodities, each specifying their own prices and grid capacities [see `PR #1946 <https://www.github.com/FlexMeasures/flexmeasures/pull/1946>`_, `PR #2172 <https://www.github.com/FlexMeasures/flexmeasures/pull/2172>`_, `PR #2235 <https://www.github.com/FlexMeasures/flexmeasures/pull/2235>`_, `PR #2271 <https://www.github.com/FlexMeasures/flexmeasures/pull/2271>`_, `PR #2355 <https://www.github.com/FlexMeasures/flexmeasures/pull/2355>`_ and `PR #2380 <https://www.github.com/FlexMeasures/flexmeasures/pull/2380>`_]
* Support multiple feeders to a shared storage [see `PR #2001 <https://www.github.com/FlexMeasures/flexmeasures/pull/2001>`_, `PR #2321 <https://www.github.com/FlexMeasures/flexmeasures/pull/2321>`_, `PR #2322 <https://www.github.com/FlexMeasures/flexmeasures/pull/2322>`_, `PR #2325 <https://www.github.com/FlexMeasures/flexmeasures/pull/2325>`_ and `PR #2431 <https://www.github.com/FlexMeasures/flexmeasures/pull/2431>`_]
* Add support for intermediate power constraints on groups of devices, via a new ``group`` field in the storage flex-model [see `PR #2276 <https://www.github.com/FlexMeasures/flexmeasures/pull/2276>`_]
* In the UI, asset and sensor charts now render with Apache ECharts (canvas) by default, for much faster drawing and interaction on dense time series, while staying visually and functionally equivalent to the previous Vega-Lite charts, which remain available as a fallback via a toggle [see `PR #2234 <https://www.github.com/FlexMeasures/flexmeasures/pull/2234>`_ and `PR #2399 <https://www.github.com/FlexMeasures/flexmeasures/pull/2399>`_]
* The API is now rate-limited, with a generous default limit on all endpoints and a stricter limit on triggering schedules and forecasts (which only counts triggers we accepted). Limits are configurable, and can be set per organisation by putting its account on a plan, which hosts create with ``flexmeasures add plan`` and platform admins assign from the organisation's page in the UI; play servers are exempt, as they run simulations. See :ref:`plans-and-rate-limiting` [see `PR #2306 <https://www.github.com/FlexMeasures/flexmeasures/pull/2306>`_ and `PR #2407 <https://www.github.com/FlexMeasures/flexmeasures/pull/2407>`_]
* New storage flex-model field ``operation-modes`` confines a device's power to one of several power bands, following the S2 standard's operation modes — for example, a device that is either off or running at one fixed power [see `PR #2278 <https://www.github.com/FlexMeasures/flexmeasures/pull/2278>`_]
* Extended ``GET /api/v3_0/jobs/<uuid>`` with a ``result`` field containing ``unresolved`` and ``resolved`` soft state-of-charge constraint analysis (``soc-minima``/``soc-maxima`` violations or satisfied constraints, keyed by asset ID) for scheduling jobs; both arrays are empty when no SoC constraints were defined [see `PR #2072 <https://www.github.com/FlexMeasures/flexmeasures/pull/2072>`_]
* Extended the scheduling job ``result`` field with a ``num-beliefs`` field reporting the total number of beliefs (scheduled values) saved to the database [see `PR #2280 <https://www.github.com/FlexMeasures/flexmeasures/pull/2280>`_]
* New ``inflexible-consumption`` and ``inflexible-production`` flex-context fields make explicit how the sign of each inflexible device's power data should be read (positive values denote consumption resp. production), accepting sensor references with optional source filters; they replace the now-deprecated ``inflexible-device-sensors`` field (bare sensor IDs, sign read from each sensor's ``consumption_is_positive`` attribute), which remains supported [see `PR #2358 <https://www.github.com/FlexMeasures/flexmeasures/pull/2358>`_]
* Support for creating new assets by using another asset as a template from the UI. [see `PR #2195 <https://www.github.com/FlexMeasures/flexmeasures/pull/2195>`_ and `PR #2268 <https://www.github.com/FlexMeasures/flexmeasures/pull/2268>`_
* Breaking behaviour change: ``soc-targets`` are now relaxed along with the other state-of-charge constraints, instead of always being enforced as hard equality constraints. A target that cannot be reached is breached at a price (falling short is priced like a ``soc-minima`` breach, overshooting like a ``soc-maxima`` breach) and reported among the unresolved constraints, rather than making the whole scheduling job fail as infeasible. Set ``relax-constraints`` (or both ``relax-constraints`` and ``relax-soc-constraints``) to ``False`` to keep targets hard [see `PR #2390 <https://www.github.com/FlexMeasures/flexmeasures/pull/2390>`_]
* An inflexible (unschedulable) device can be modelled as its own asset by giving its flex-model entry a single ``inflexible-consumption`` or ``inflexible-production`` sensor reference; such a device joins a ``group`` like any other member, so its fixed (measured) load counts towards the group's intermediate power constraint [see `PR #2374 <https://www.github.com/FlexMeasures/flexmeasures/pull/2374>`_]
* Forecasting regressors can filter their input beliefs by data source, source type, excluded source type, or source organisation [see `PR #2347 <https://github.com/FlexMeasures/flexmeasures/pull/2347>`_]
* When multiple selected sources record a belief about the same event at the same belief time, forecasting pipelines now resolve the collision deterministically: the order of an explicit ``sources`` list decides precedence (first listed wins), and otherwise the highest source ID wins after selecting the latest version within each source family [see `PR #2347 <https://github.com/FlexMeasures/flexmeasures/pull/2347>`_]
* Filter organisations by account role in the Accounts API and organisation list UI [see `PR #2353 <https://www.github.com/FlexMeasures/flexmeasures/pull/2353>`_]
* The flex-context editor now also shows the fields that scheduling the asset would inherit from parent assets — uneditable, with buttons to jump to the editor of the defining parent asset or to override the field on the asset itself [see `PR #2346 <https://www.github.com/FlexMeasures/flexmeasures/pull/2346>`_]
* Show asset annotations in asset charts: a lightly shaded time band across all subcharts, darkening with a tooltip (showing the annotation text and source) when hovered in a subchart; alerts get a warning hue, and instant annotations render as a vertical rule with a top marker; also adds a ``GET /api/v3_0/assets/<id>/chart_annotations`` endpoint [see `PR #2312 <https://www.github.com/FlexMeasures/flexmeasures/pull/2312>`_]
* Floor off-clock API datetimes to a non-instantaneous sensor's resolution by default when ingesting sensor data, uploading sensor data, and handling scheduler flex-model timed events; configurable with the ``floor_datetimes_to_resolution`` sensor attribute [see `PR #2146 <https://www.github.com/FlexMeasures/flexmeasures/pull/2146>`_ and `PR #2194 <https://www.github.com/FlexMeasures/flexmeasures/pull/2194>`_]
* Breaking behaviour change: the top-level flex-context's ``relax-constraints`` field now defaults to ``True`` (matching the default already used within each ``commodities`` entry), so constraint violations are softly penalized by default instead of being hard constraints, unless explicitly set to ``False``. ``relax-constraints`` no longer covers the device ``consumption-capacity`` and ``production-capacity`` at all, which stay hard unless relaxed by name, either by setting ``relax-capacity-constraints`` or by setting the device breach prices yourself. A directional device capacity may state a physical impossibility (a heat pump that cannot produce) rather than an economic preference, and a default should not make that breachable at a price. Explicitly given device breach prices are also respected now, instead of being overwritten by the defaults [see `PR #2172 <https://www.github.com/FlexMeasures/flexmeasures/pull/2172>`_ and `PR #2398 <https://www.github.com/FlexMeasures/flexmeasures/pull/2398>`_]
* In the UI, asset and sensor lists can be filtered by ID prefix through API-backed search fields [see `PR #2231 <https://www.github.com/FlexMeasures/flexmeasures/pull/2231>`_]
* Support configurable lower and upper bounds and snapping for forecast post-processing [see `PR #2273 <https://www.github.com/FlexMeasures/flexmeasures/pull/2273>`_]
* Sensor references in flex-model and flex-context support various ways of filtering by source [see `PR #2209 <https://www.github.com/FlexMeasures/flexmeasures/pull/2209>`_]
* Create toy tutorial accounts with kW-scale power sensors and ``EUR/kWh`` day-ahead prices [see `PR #2223 <https://www.github.com/FlexMeasures/flexmeasures/pull/2223>`_]
* Let storage scheduling infer missing ``power-capacity`` from directional device capacities before falling back to site capacity, and default the missing opposite capacity to zero when only a non-zero ``consumption-capacity`` or ``production-capacity`` is configured [see `PR #2222 <https://www.github.com/FlexMeasures/flexmeasures/pull/2222>`_]
* In the UI, the flex-context editor supports editing commitments (name, baseline and deviation prices, each accepting a fixed value or a sensor), also within each commodity context; the commitment's commodity follows the commodity tab being edited, and new commitments start with zero-valued baseline and prices [see `PR #2287 <https://www.github.com/FlexMeasures/flexmeasures/pull/2287>`_]
* A commitment in the flex-context now requires a ``baseline`` and at least one deviation price (``up-price`` and/or ``down-price``), as already documented; commitment costs are reported in the scheduling results under the user-given name (with a ``(custom)`` suffix in the rare case the name collides with a scheduler-internal commitment name) [see `PR #2287 <https://www.github.com/FlexMeasures/flexmeasures/pull/2287>`_]
* Support commodity-converting devices, such as a CHP, e-boiler or heat pump, by describing each of the device's commodity ports as a flex-model entry sharing one ``coupling`` group with fixed flow ratios (``coupling-coefficient``) [see `PR #2218 <https://www.github.com/FlexMeasures/flexmeasures/pull/2218>`_]
* Commodities without energy prices in the flex-context (e.g. a heat or steam network without a grid connection) are scheduled as internal nodes whose devices must balance each other at every time step [see `PR #2289 <https://www.github.com/FlexMeasures/flexmeasures/pull/2289>`_]
* Commodity contexts that omit grid-connection fields (prices and site capacities) now get smart defaults instead of failing or silently leaving the grid unconstrained — for instance, a bare ``{"commodity": "gas"}`` is treated as having no grid connection; see :ref:`commodity_context_defaults` for the full rules [see `PR #2272 <https://www.github.com/FlexMeasures/flexmeasures/pull/2272>`_]
* CLI support for adding/editing account attributes [see `PR #2242 <https://www.github.com/FlexMeasures/flexmeasures/pull/2242>`_]
* Improve chart axis domain for event values not around zero, with a per-sub-chart ``y-axis`` option in ``sensors_to_show`` (default ``zero``, which pads the axis out to include zero) that can be set to ``data`` to fit a sub-chart's y-axis to the values shown, to an explicit ``[min, max]`` domain that the axis will cover at least (expanding to fit data beyond it), or to a strict ``{"min": min, "max": max}`` domain that the axis will never exceed (clamping data beyond it, with a warning when that happens), editable from the graph editor [see `PR #2244 <https://www.github.com/FlexMeasures/flexmeasures/pull/2244>`_]
* Sensor references on variable-quantity flex-model and flex-context fields now accept a ``default`` fallback quantity, e.g. ``{"sensor": 50, "default": "0 kWh"}``, filling the time slots for which the referenced sensor holds no value; also settable from the flex-model UI. Note that a fallback of ``0`` on a directional capacity makes that capacity a hard bound wherever the sensor is silent for the whole scheduling window [see `PR #2405 <https://www.github.com/FlexMeasures/flexmeasures/pull/2405>`_]
* Breaking behaviour change: the built-in storage fallback scheduler has been retired, so an infeasible storage problem now fails with its failure reason instead of silently saving a fallback schedule; ``FLEXMEASURES_FALLBACK_REDIRECT`` is now only relevant for custom schedulers that define a fallback scheduler [see `PR #2252 <https://www.github.com/FlexMeasures/flexmeasures/pull/2252>`_]
* Breaking behaviour change: the specific ``relax-soc-constraints`` and ``relax-site-capacity-constraints`` flags now follow the umbrella ``relax-constraints`` flag (which now defaults to true, see above) unless they are set explicitly, in which case they take precedence for their respective constraints, in either direction (previously, these flags were independent opt-ins defaulting to false); also fixed: explicitly set breach prices (including zero prices) are no longer overwritten with default breach prices when relaxation is enabled, and when only one breach price of the ``soc-minima``/``soc-maxima`` (or site capacity) pair is set explicitly, the other one still gets its default [see `PR #2252 <https://www.github.com/FlexMeasures/flexmeasures/pull/2252>`_]
* New ``FLEXMEASURES_LP_SOLVER_OPTIONS`` config setting to pass solver options to the scheduling solver, validated against the installed HiGHS build so that unknown or unsupported options raise instead of being silently ignored [see `PR #2283 <https://www.github.com/FlexMeasures/flexmeasures/pull/2283>`_]
* The ``group`` field now also accepts a ``{"asset": <id>}`` reference (in addition to ``{"sensor": <id>}``), allowing intermediate power constraints to be defined entirely from flex-models stored on the asset tree, with results saved via the group's ``consumption``/``production`` output sensors, without needing any flex-model in the scheduling trigger [see `PR #2276 <https://www.github.com/FlexMeasures/flexmeasures/pull/2276>`_]
* Flex-context commitments can be scoped to a subset of devices, via a new optional ``sensors`` list (any devices, possibly across electrical groups) or ``group`` reference (an electrical group's members); the commitment binds the net signed aggregate flow (consumption positive, production negative) of those devices — flexible and inflexible alike — as one commitment, instead of binding each device separately [see `PR #2295 <https://www.github.com/FlexMeasures/flexmeasures/pull/2295>`_]
* Migrate the asset tree in the UI's Structure tab from Vega to ECharts, adding interactive pan/zoom navigation and refreshed node styling [see `PR #2025 <https://www.github.com/FlexMeasures/flexmeasures/pull/2025>`_ and `PR #2365 <https://www.github.com/FlexMeasures/flexmeasures/pull/2365>`_]

Infrastructure / Support
-------------------------

* Support storing encrypted connection secrets on organisations and assets, including utility functions, encryption key configuration, CLI commands to set and delete secrets, and UI tables that show stored secret names and optional expiration times without exposing their values [see `PR #2236 <https://www.github.com/FlexMeasures/flexmeasures/pull/2236>`_]
* Standardize job-trigger API responses to return ``202 Accepted`` and a canonical ``job`` field, and likewise return ``202 Accepted`` when polling a schedule whose job has not finished yet; legacy response fields such as ``schedule`` and ``forecast`` are preserved for backward-compatibility but marked deprecated with migration guidance in :ref:`api_background_jobs`. Hosts still serving clients that require synchronous ingestion or the previous trigger and schedule-polling status codes can opt individual assets back in, see :ref:`legacy-job-client-config` [see `PR #2224 <https://github.com/FlexMeasures/flexmeasures/pull/2224>`_, `PR #2429 <https://github.com/FlexMeasures/flexmeasures/pull/2429>`_ and `PR #2432 <https://github.com/FlexMeasures/flexmeasures/pull/2432>`_].
* Warn on startup when ``TRUSTED_HOSTS`` is unset, as that lets clients poison the URLs FlexMeasures generates, such as password reset links; the setting can now also be given as a comma-separated environment variable, and the ``development`` environment trusts loopback hosts by default (so reaching a development server by its LAN address or through a tunnel now means listing that host) [see `PR #2389 <https://www.github.com/FlexMeasures/flexmeasures/pull/2389>`_]
* Upgraded dependencies [see `PR #1485 <https://www.github.com/FlexMeasures/flexmeasures/pull/1485>`_, `PR #2215 <https://www.github.com/FlexMeasures/flexmeasures/pull/2215>`_, `PR #2243 <https://www.github.com/FlexMeasures/flexmeasures/pull/2243>`_, `PR #2348 <https://www.github.com/FlexMeasures/flexmeasures/pull/2348>`_ and `PR #2388 <https://www.github.com/FlexMeasures/flexmeasures/pull/2388>`_]
* Add a ``FLEXMEASURES_SENTRY_DAILY_RATE_LIMIT`` setting for spreading a host's Sentry error allowance across the month with a fail-open daily Redis counter, and send the startup error about the database schema not being at the Alembic head revision to Sentry at most once per UTC calendar day per pair of current and expected revisions (it is still logged in full on every start) [see `PR #2366 <https://www.github.com/FlexMeasures/flexmeasures/pull/2366>`_]
* Shrink the scheduler's mixed-integer program for one-way devices: where a device can only consume or only produce, its power-sign binaries and their big-M constraints are dropped, as simultaneous consumption and production is already ruled out by the power bounds [see `PR #2412 <https://www.github.com/FlexMeasures/flexmeasures/pull/2412>`_]
* ``uv run poe clean-db`` now works on macOS as well, takes its arguments as ``--db-name my-db --db-user my-user``, reads your answers to its prompts, and handles names containing a dash [see `PR #2408 <https://www.github.com/FlexMeasures/flexmeasures/pull/2408>`_]
* The database migration for this release splits each stored flex-context's ``inflexible-device-sensors`` field into ``inflexible-consumption``/``inflexible-production`` sensor references, classifying each sensor by its ``consumption_is_positive`` attribute (behavior-preserving; sensor attributes themselves are kept). Downgrading merges them back into bare sensor IDs, dropping any source filters added in the meantime [see `PR #2358 <https://www.github.com/FlexMeasures/flexmeasures/pull/2358>`_]
* Speed up listing assets: eager-load each asset's sensors instead of lazy-loading them one query per asset during serialization, and skip loading sensors entirely for field-filtered responses that do not include them [see `PR #2363 <https://www.github.com/FlexMeasures/flexmeasures/pull/2363>`_]
* Speed up scheduling jobs by building the scheduling problem directly with the HiGHS Python API (``highspy``), bypassing Pyomo's model construction and solution-ingestion overhead (roughly a second for a single-device job, and several seconds for multi-device jobs); this direct backend is the new default for the ``FLEXMEASURES_LP_SOLVER`` setting (``"highspy"``), while any Pyomo-based solver (e.g. the previous default ``"appsi_highs"``, or ``"cbc"``) remains available as before [see `PR #2364 <https://www.github.com/FlexMeasures/flexmeasures/pull/2364>`_]
* Speed up post-processing of sensor data searches: latest-version filtering, deterministic-belief selection per event and chart-data serialization are now vectorized (up to three orders of magnitude faster on large search results) [see `PR #2328 <https://www.github.com/FlexMeasures/flexmeasures/pull/2328>`_]
* Speed up scheduling on longer horizons using a recursive stock model, making the solve time linear with the horizon instead of quadratic (about 10x faster solves at the 2-day default horizon, 23x at 3 days) [see `PR #2282 <https://www.github.com/FlexMeasures/flexmeasures/pull/2282>`_]
* Documentation: new Concepts sections for time-series beliefs and flexibility configuration, explaining belief times and the ``prior`` and ``horizon`` fields, and expanded the scheduling overview with practical API examples and diagrams. [see `PR #2420 <https://www.github.com/FlexMeasures/flexmeasures/pull/2420>`_]
* Documentation: Add a hands-on data-ingestion tutorial with executable FlexMeasures Client examples for Excel and CSV uploads and export scripts [see `PR #2376 <https://www.github.com/FlexMeasures/flexmeasures/pull/2376>`_]
* Documentation: Bring the ``device_scheduler`` formulation up to date with the model the scheduler builds, covering sub-commitments, stock groups, per-commodity EMS constraint groups, device-scoped and stock commitments, flow coupling, balance groups and power bands, plus the binary variables that make it a mixed-integer program [see `PR #2394 <https://www.github.com/FlexMeasures/flexmeasures/pull/2394>`_]
* Document ``SECURITY_TWO_FACTOR`` and related 2FA configuration settings [see `PR #2340 <https://www.github.com/FlexMeasures/flexmeasures/pull/2340>`_]
* Documentation section on the modelling choice for recording measurements, forecasts and schedules under one or multiple sensors [see `PR #2217 <https://www.github.com/FlexMeasures/flexmeasures/pull/2217>`_]
* Document source filters better, and make use of the source-types filter in the PV curtailment tutorial [see `PR #2261 <https://www.github.com/FlexMeasures/flexmeasures/pull/2261>`_]
* Document suggested cloud architecture [see `PR #2245 <https://www.github.com/FlexMeasures/flexmeasures/pull/2245>`_]
* Document the ``TRUSTED_HOSTS`` setting to safeguard against host poisoning from clients [see `PR #2246 <https://www.github.com/FlexMeasures/flexmeasures/pull/2246>`_]
* Document the various ways to inspect a (scheduling) job [see `PR #2247 <https://www.github.com/FlexMeasures/flexmeasures/pull/2247>`_]
* Documentation: Make toy tutorials robust against pre-existing IDs [see `PR #2269 <https://www.github.com/FlexMeasures/flexmeasures/pull/2269>`_]
* Document multi-tenancy and consultancy tenant structures for hosts [see `PR #2176 <https://www.github.com/FlexMeasures/flexmeasures/pull/2176>`_]
* Prepare the ``device_scheduler`` to deal with commitments per device group [see `PR #1934 <https://www.github.com/FlexMeasures/flexmeasures/pull/1934>`_]
* Price fields in the flex-context (including nested commitment prices, which are now also held to the flex-context's shared currency) are selected for currency validation by field type (``PriceField``) instead of by name suffix [see `PR #2311 <https://www.github.com/FlexMeasures/flexmeasures/pull/2311>`_]
* ``flexmeasures db upgrade`` now runs ``VACUUM ANALYZE`` after upgrading by default, so Postgres has fresh planner statistics right after a migration; opt out with ``--no-vacuum`` [see `PR #2333 <https://www.github.com/FlexMeasures/flexmeasures/pull/2333>`_]
* Automate Docker Hub image publishing and a PyPI install smoke test on release, add a manually-triggered QA workflow that runs the toy tutorials and HEMS walkthrough against a local Docker Compose stack, and add a helper script to list merged PRs since the last tag [see `PR #2260 <https://www.github.com/FlexMeasures/flexmeasures/pull/2260>`_]
* Warn hosts when the database schema is not at the latest migration, and skip startup template provisioning until migrations are applied [see `PR #2309 <https://www.github.com/FlexMeasures/flexmeasures/pull/2309>`_]
* Avoid creating default data while running database maintenance commands such as ``flexmeasures db upgrade`` and ``flexmeasures db-ops restore``, so hosts can upgrade or restore databases without startup provisioning touching an outdated or partially restored schema [see `PR #2428 <https://www.github.com/FlexMeasures/flexmeasures/pull/2428>`_]
* Add ``FLEXMEASURES_DEFAULT_JOB_TIMEOUT`` and ``FLEXMEASURES_JOB_TIMEOUT`` settings for configuring RQ job timeouts globally and per queue, and log actionable guidance when a forecasting job times out [see `PR #2318 <https://github.com/FlexMeasures/flexmeasures/pull/2318>`_]
* Stop manual runs of the Docker publishing workflow from overwriting the ``latest`` image tag, and let them opt in to it explicitly [see `PR #2316 <https://www.github.com/FlexMeasures/flexmeasures/pull/2316>`_]
* Add a pre-commit hook that blocks image files (png, jpg, gif, bmp, tiff, webp, ico, psd) from being committed outside of ``flexmeasures/ui/static/`` and ``documentation/``, to protect the git history from binary bloat; screenshots belong in the ``FlexMeasures/screenshots`` repo instead [see `PR #2315 <https://www.github.com/FlexMeasures/flexmeasures/pull/2315>`_]
* Schedulers track devices via a typed device inventory, which classifies every flex-model entry once and serves as the single source of truth for device roles and canonical device indices [see `PR #2321 <https://www.github.com/FlexMeasures/flexmeasures/pull/2321>`_ and `PR #2360 <https://www.github.com/FlexMeasures/flexmeasures/pull/2360>`_]
* Run the HEMS release QA example in play mode so simulation loops are not blocked by API rate limits [see `PR #2422 <https://www.github.com/FlexMeasures/flexmeasures/pull/2422>`_]
* Make release QA select the applicable client tutorials and installation method for the chosen client version [see `PR #2432 <https://github.com/FlexMeasures/flexmeasures/pull/2432>`_]

Bugfixes
-----------
* Clear cached authentication state between tests, so that one test's login can no longer leak into later tests [see `PR #2424 <https://www.github.com/FlexMeasures/flexmeasures/pull/2424>`_]
* Include the Excel reader in default installations so XLSX sensor-data uploads work outside test environments [see `PR #2376 <https://www.github.com/FlexMeasures/flexmeasures/pull/2376>`_]
* In a multi-device flex-model, a device without a stock (e.g. a converter port or curtailable generator) silently disabled constraint validation for all devices after it; validation now covers every device, and also newly checks that each device's power bounds do not contradict each other, so a contradictory hard bound fails with a clear per-time-step message instead of a bare solver infeasibility [see `PR #2252 <https://www.github.com/FlexMeasures/flexmeasures/pull/2252>`_]
* The scheduler now rejects a commitment that no constraint would bind — a stock commitment naming no device or known stock group, or a commodity commitment for a commodity that no commitment maps devices to — instead of silently dropping it from the problem, or letting a favourably priced deviation make the problem unbounded; the error names the commitment [see `PR #2410 <https://www.github.com/FlexMeasures/flexmeasures/pull/2410>`_ and `PR #2413 <https://www.github.com/FlexMeasures/flexmeasures/pull/2413>`_]
* Show icons for more asset types in the UI's asset structure view, which previously fell back to a question mark: the ``wind``, ``process`` and ``heat-storage`` types that FlexMeasures seeds by default, and EV infrastructure under its various names (such as ``one-way_evse``, ``two-way_evse``, ``evse``, ``charging_station`` and ``charging_hub``) and building services equipment (``hvac``, ``ahu``, ``dhw``, ``heatpump``, ``chiller``, ``lighting`` and ``other-loads``). Asset type names are now matched ignoring case and separators, so an asset type named ``charge-point`` gets the same icon as ``chargepoint`` [see `PR #2391 <https://www.github.com/FlexMeasures/flexmeasures/pull/2391>`_]
* Replaying a chart for a past window no longer shows annotations that were only recorded later; annotation searches and the ``chart_annotations`` endpoints can now be scoped by recording (belief) time [see `PR #2367 <https://www.github.com/FlexMeasures/flexmeasures/pull/2367>`_]
* Continuing the query-parameter cleanup started in PR #2352: the chart-related endpoints now use ``prior``, ``start``, ``end`` and hyphenated field names, with a new ``duration`` field to derive a missing ``start``/``end``; old spellings keep working as legacy aliases [see `PR #2367 <https://www.github.com/FlexMeasures/flexmeasures/pull/2367>`_]
* Scheduling jobs no longer print ``Job ... made schedule.`` before ``scheduler.compute()`` runs (only after a successful schedule) [see `PR #2342 <https://www.github.com/FlexMeasures/flexmeasures/pull/2342>`_]
* ``flexmeasures add user --roles`` now correctly accepts a comma-separated list of roles (and repeated ``--roles`` options) instead of creating one role whose name contains commas [see `PR #2339 <https://www.github.com/FlexMeasures/flexmeasures/pull/2339>`_]
* A ``production-capacity`` or ``consumption-capacity`` that is zero throughout the scheduling window is now enforced strictly, even where device capacity relaxation is in effect, so one-way devices such as heat pumps and one-way chargers can no longer be scheduled in the forbidden direction. A zero covering only part of the window still expresses a preference and remains breachable, so keeping a device idle during part of a schedule (an EV charger during a calendar car reservation, say) works as before [see `PR #2345 <https://www.github.com/FlexMeasures/flexmeasures/pull/2345>`_]
* Raise a clear ``ValueError`` when a flex-model references a missing sensor ID instead of ``AttributeError: 'NoneType' object has no attribute 'asset_id'`` [see `PR #2343 <https://www.github.com/FlexMeasures/flexmeasures/pull/2343>`_]
* Read ``SECURITY_TWO_FACTOR`` from the environment, as the installation docs advise, and parse boolean settings from the environment properly, so for example ``DEBUG=False`` or ``MAIL_USE_TLS=False`` no longer count as enabled; also read ``SENTRY_DSN`` from the environment (the misspelled ``SENTRY_SDN``, as previously documented, remains accepted as a fallback) [see `PR #2341 <https://www.github.com/FlexMeasures/flexmeasures/pull/2341>`_]
* Fix column sorting on the assets page, including when combined with the search filter [see `PR #2314 <https://www.github.com/FlexMeasures/flexmeasures/pull/2314>`_]
* Fix forecasting with past or future regressors, which raised a ``TypeError`` on pandas 2.2 and higher [see `PR #2303 <https://www.github.com/FlexMeasures/flexmeasures/pull/2303>`_]
* Show why a CLI option was rejected (e.g. "No account found with id 9999") instead of only echoing the offending value [see `PR #2303 <https://www.github.com/FlexMeasures/flexmeasures/pull/2303>`_]
* Fix the task detail page returning a 500 for jobs whose meta data is not JSON-serializable [see `PR #2303 <https://www.github.com/FlexMeasures/flexmeasures/pull/2303>`_]
* Roll back before retrying the query behind ``[GET] /api/ops/getLatestTaskRun``, which otherwise reports an aborted transaction instead of the original database error [see `PR #2303 <https://www.github.com/FlexMeasures/flexmeasures/pull/2303>`_]
* Stamp a ``LatestTaskRun`` with the time it is recorded, rather than with the time the FlexMeasures process started [see `PR #2304 <https://www.github.com/FlexMeasures/flexmeasures/pull/2304>`_]
* Let storage scheduling treat missing constant SoC bounds as unconstrained lower or upper bounds [see `PR #2221 <https://www.github.com/FlexMeasures/flexmeasures/pull/2221>`_]
* Allow root assets belonging to different accounts to share the same name, while keeping asset names unique among root assets within the same account and among children of the same parent [see `PR #2226 <https://www.github.com/FlexMeasures/flexmeasures/pull/2226>`_]
* Fix queued train-predict forecasting jobs losing their resolved forecast window or failing on detached database objects in workers [see `PR #2035 <https://www.github.com/FlexMeasures/flexmeasures/pull/2035>`_]
* Official Docker image builds now pin the installed package metadata to the GitHub release tag and verify that the published image reports that version [see `PR #2425 <https://www.github.com/FlexMeasures/flexmeasures/pull/2425>`_]


v0.33.1 | July 1, 2026
============================

Bugfixes
-----------
* Allow flex-model and flex-context to be missing from scheduling requests, because by now the whole flex-config can be defined on assets (in the db) instead [see `PR #2237 <https://www.github.com/FlexMeasures/flexmeasures/pull/2237>`_]
* Improve auth checks on editing user roles [see `PR #2228 <https://www.github.com/FlexMeasures/flexmeasures/pull/2228>`_]
* Fix Chart Point sessions chart [see `PR #2259 <https://www.github.com/FlexMeasures/flexmeasures/pull/2259>`_]

Infrastructure / Support
------------------------
* Filter handled untrusted-host ``SecurityError`` events out of Sentry, alongside the existing 404 filtering [see `PR #2257 <https://www.github.com/FlexMeasures/flexmeasures/pull/2257>`_]


v0.33.0 | June 1, 2026
============================

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/v033-copy-asset-account-sources/>`_.

.. note:: It is recommended to assign a worker to the ``ingestion`` queue (or configure existing workers to handle it, as well),
          so that sensor data posted via the API is processed asynchronously [see `PR #2101 <https://www.github.com/FlexMeasures/flexmeasures/pull/2101>`_].
          For instance, using:

          .. code-block:: bash

             $ flexmeasures jobs run-worker --queue "forecasting|scheduling|ingestion"

.. warning:: We are deprecating ``FLEXMEASURES_MONITORING_MAIL_RECIPIENTS`` in favor of ``FLEXMEASURES_DEFAULT_MONITORING_MAIL_RECIPIENTS``.

New features
-------------
* Added API and UI support for copying assets and their subtrees [see `PR #2017 <https://www.github.com/FlexMeasures/flexmeasures/pull/2017>`_ and `PR #2120 <https://www.github.com/FlexMeasures/flexmeasures/pull/2120>`_]
* Added a unified job status endpoint ``GET /api/v3_0/jobs/<uuid>`` to retrieve the current execution status and result message for any background job [see `PR #2141 <https://www.github.com/FlexMeasures/flexmeasures/pull/2141>`_]
* Improve UX after deleting a child asset through the UI [see `PR #2119 <https://www.github.com/FlexMeasures/flexmeasures/pull/2119>`_]
* Allow admins and consultants to create accounts via a new ``POST /api/v3_0/accounts`` endpoint and a corresponding UI form, and let admins edit account roles in the account UI [see `PR #2176 <https://www.github.com/FlexMeasures/flexmeasures/pull/2176>`_]
* Improve source filtering in the sensor data GET endpoint by exposing the documented query parameters in Swagger and allowing filtering by the account linked to data sources [see `PR #2083 <https://www.github.com/FlexMeasures/flexmeasures/pull/2083>`_ and `PR #2151 <https://www.github.com/FlexMeasures/flexmeasures/pull/2151>`_]
* Support sensor references for efficiency fields in storage flex-models [see `PR #2142 <https://www.github.com/FlexMeasures/flexmeasures/pull/2142>`_]
* Introduce the ``consumption`` and ``production`` flex-model fields for the ``StorageScheduler`` to save schedules to [see `PR #2190 <https://www.github.com/FlexMeasures/flexmeasures/pull/2190>`_ and `PR #2213 <https://www.github.com/FlexMeasures/flexmeasures/pull/2213>`_]
* Add ``flexmeasures jobs inspect-job`` CLI command to show job status and metadata information (similar to the job status endpoint in the API) [see `PR #2202 <https://www.github.com/FlexMeasures/flexmeasures/pull/2202>`_]
* New ``GET /api/v3_0/sources`` endpoint to list accessible data sources and defined types, with ``only_latest=true`` by default to return only the most recent version per source [see `PR #2126 <https://www.github.com/FlexMeasures/flexmeasures/pull/2126>`_]
* Add support for filtering sensor data GET requests by ``source-type`` on ``/api/v3_0/sensors/<id>/data`` [see `PR #2127 <https://www.github.com/FlexMeasures/flexmeasures/pull/2127>`_]
* Making monitoring alerts more flexible: allow ``flexmeasures monitor`` alerts to target one or more user IDs or email addresses with ``--recipient``; ``flexmeasures monitor last-seen`` can now narrow monitored users to one or more accounts with ``--account`` or to client accounts with ``--consultancy`` [see `PR #2158 <https://www.github.com/FlexMeasures/flexmeasures/pull/2158>`_]
* Improve LightGBM daily seasonal lag handling for sub-hourly forecasting sensors [see `PR #2157 <https://www.github.com/FlexMeasures/flexmeasures/pull/2157>`_]
* Extend ``flexmeasures add holidays`` with timezone-aware local-midnight storage, ``holidays`` package subdivisions and categories, and specific ``workalendar`` calendar classes [see `PR #2178 <https://www.github.com/FlexMeasures/flexmeasures/pull/2178>`_]
* Add ``annotation-regressors`` to the forecasting pipeline config schema for using stored annotations as binary regressors [see `PR #2178 <https://www.github.com/FlexMeasures/flexmeasures/pull/2178>`_]

Infrastructure / Support
-------------------------
* Move sensor data ingestion to a job queue for improved performance when POSTing large amounts of data to the sensor data API, returning a ``202 Accepted`` response with a job status URL when queued [see `PR #2101 <https://www.github.com/FlexMeasures/flexmeasures/pull/2101>`_ and `PR #2207 <https://www.github.com/FlexMeasures/flexmeasures/pull/2207>`_]
* Remove legacy rolling viewpoint forecasting code and utilities after migrating to fixed-point forecasting [see `PR #2082 <https://www.github.com/FlexMeasures/flexmeasures/pull/2082>`_]
* Upgraded dependencies [see `PR #2114 <https://www.github.com/FlexMeasures/flexmeasures/pull/2114>`_, `PR #2148 <https://www.github.com/FlexMeasures/flexmeasures/pull/2148>`_, `PR #2161 <https://www.github.com/FlexMeasures/flexmeasures/pull/2161>`_ and `PR #2177 <https://www.github.com/FlexMeasures/flexmeasures/pull/2177>`_]
* Let RQ Dashboard job page load even when job data includes non-JSON-serializable values [see `PR #2200 <https://www.github.com/FlexMeasures/flexmeasures/pull/2200>`_]
* Run ``flexmeasures jobs run-worker`` with RQ's embedded scheduler on by default so jobs created with ``enqueue_in`` are promoted from the scheduled registry when due; pass ``--without-scheduler`` to disable [see `PR #2112 <https://www.github.com/FlexMeasures/flexmeasures/pull/2112>`_]
* Support filtering time series data by data source account [`PR #2065 <https://www.github.com/FlexMeasures/flexmeasures/pull/2065>`_]
* Speed up finding the data sources associated with a sensor and the sensors associated with a data source [`PR #2151 <https://www.github.com/FlexMeasures/flexmeasures/pull/2151>`_]
* Speed up sensor stats, especially potent when viewing sensors stats over a large sensor history [`PR #2173 <https://www.github.com/FlexMeasures/flexmeasures/pull/2173>`_]
* Various smaller fixes in documenting scheduling endpoints and flex-model fields [`PR #2122 <https://www.github.com/FlexMeasures/flexmeasures/pull/2122>`_]
* Add cross-cutting Copilot instruction files to ``.github/instructions/`` covering atomic commits, changelog format, docstrings, error handling, Marshmallow schemas, pre-commit hooks, testing, timezone awareness, and UI terminology [see `PR #2198 <https://www.github.com/FlexMeasures/flexmeasures/pull/2198>`_]
* Ignore stale asset references in ``sensors_to_show`` so chart endpoints and the graph editor remain usable, and automatically prune those references when deleting assets [see `PR #2210 <https://www.github.com/FlexMeasures/flexmeasures/pull/2210>`_]

Bugfixes
-----------
* Fix forecasting covariate assembly to retain the latest known value per regressor when regressors have different belief times for the same event [see `PR #2155 <https://www.github.com/FlexMeasures/flexmeasures/pull/2155>`_]
* Fix ``StorageScheduler`` crash (``AttributeError: 'NoneType' object has no attribute 'event_resolution'``) when scheduling a site whose asset tree contains non-storage devices with only a ``power-capacity`` in their ``flex-model`` (no ``sensor`` key) [see `PR #2085 <https://www.github.com/FlexMeasures/flexmeasures/pull/2085>`_]
* Fix DST transition handling by supporting both native Python ``datetime`` and pandas ``Timestamp`` objects in time series segment processing, preventing ``AttributeError`` when processing segments with differing UTC offsets [see `PR #2197 <https://github.com/FlexMeasures/flexmeasures/pull/2197>`_]
* Fix forecasting regressor filtering to use only regressor beliefs known at the forecast ``belief_time`` [see `PR #2134 <https://www.github.com/FlexMeasures/flexmeasures/pull/2134>`_]
* Make the sensor page forecast button train from available sensor history instead of the default 30-day window [see `PR #2187 <https://www.github.com/FlexMeasures/flexmeasures/pull/2187>`_]
* Check read permissions for sensors referenced in forecasting and scheduling config payloads, and return a clearer 403 error when a referenced sensor is not readable [see `PR #2096 <https://www.github.com/FlexMeasures/flexmeasures/pull/2096>`_ and `PR #2125 <https://www.github.com/FlexMeasures/flexmeasures/pull/2125>`_]
* Add the missing ``force-new-job-creation`` field for triggering a schedule on an asset (tree) [see `PR #2182 <https://www.github.com/FlexMeasures/flexmeasures/pull/2182>`_]
* Clean up stale sensor references from ``flex-config`` and ``sensors_to_show`` when deleting a sensor, using JSONB queries to find affected assets before pruning those references [see `PR #2106 <https://www.github.com/FlexMeasures/flexmeasures/pull/2106>`_]
* Standardize resolution formatting across API endpoints for consistent response payloads [see `PR #2152 <https://www.github.com/FlexMeasures/flexmeasures/pull/2152>`_]
* Make the auth check for CLI commands work with ``flask``, too, instead of only with the ``flexmeasures`` alias [see `PR #2169 <https://www.github.com/FlexMeasures/flexmeasures/pull/2169>`_]
* Fix ``flexmeasures show asset`` for assets whose ``sensors_to_show`` uses the standardized ``plots`` schema [see `PR #2189 <https://www.github.com/FlexMeasures/flexmeasures/pull/2189>`_]
* Distinguish data sources with duplicate names in chart legends without showing source IDs [see `PR #2185 <https://www.github.com/FlexMeasures/flexmeasures/pull/2185>`_]
* Fix broken API endpoint links in Read the Docs output by post-processing both known API index layouts and rewriting ``(id)`` anchors [see `PR #1753 <https://www.github.com/FlexMeasures/flexmeasures/pull/1753>`_]
* Wrap Darts training ``ValueError`` about no common feature times as a clearer ``NotEnoughDataException`` when there is insufficient history for the requested forecast horizon [see `PR #2192 <https://www.github.com/FlexMeasures/flexmeasures/pull/2192>`_]
* Make Sentry also ignore 404 events, if we only log them without exc_info [`PR #2212 <https://www.github.com/FlexMeasures/flexmeasures/pull/2212>`_]


v0.32.3 | May 15, 2026
============================

Bugfixes
-----------
* Fix account UI page exposing details to users from other accounts; any logged-in user could previously view the page and see account attributes (introduced in v0.32.0), but no user/asset/sensor details [see `PR #2163 <https://www.github.com/FlexMeasures/flexmeasures/pull/2163>`_]
* Fix auth on asset creation: regular users can now create child assets (the permission check now targets the parent asset, not the current user's account), and account-admins can no longer nest assets under parents from other accounts [see `PR #2163 <https://www.github.com/FlexMeasures/flexmeasures/pull/2163>`_]
* Fix off-by-one error on sensor data deletion (button on the sensor page), which lead to not deleting the last data point in the selected time window [see `PR #2175 <https://www.github.com/FlexMeasures/flexmeasures/pull/2175>`_]
* Prevent JSON parsing failures when updating an asset's flex-config [see `PR #2162 <https://www.github.com/FlexMeasures/flexmeasures/pull/2162>`_]


v0.32.2 | May 12, 2026
============================

Bugfixes
-----------
* Fix removal of unchanged beliefs when saving data [see `PR #2159 <https://www.github.com/FlexMeasures/flexmeasures/pull/2159>`_]
* Fix soc-fields set to fixed quantities [see `PR #2160 <https://www.github.com/FlexMeasures/flexmeasures/pull/2160>`_]
* Fix disappearing plots on asset graphs during playback [see `PR #2147 <https://www.github.com/FlexMeasures/flexmeasures/pull/2147>`_]


v0.32.1 | May 5, 2026
============================

Bugfixes
-----------
* Fix account attribute saving via the API for accounts that have a consultancy account set; the PATCH endpoint no longer incorrectly rejects requests that do not include ``consultancy_account_id`` in the body [see `PR #2140 <https://www.github.com/FlexMeasures/flexmeasures/pull/2140>`_]
* Make the sensor page load much faster for sensors with lots of data, by avoiding to load statistics over all of its history by default [see `PR #2129 <https://www.github.com/FlexMeasures/flexmeasures/pull/2129>`_]
* Return a clear validation error (instead of a server ZeroDivisionError) when posting instantaneous (0-minute) data to non-instantaneous sensors via ``[POST] /sensors/(id)/data`` [see `PR #2116 <https://www.github.com/FlexMeasures/flexmeasures/pull/2116>`_]
* Fix asset form overwriting attributes [see `PR #2138 <https://www.github.com/FlexMeasures/flexmeasures/pull/2138>`_]
* Fix a bug where toast messages in flex-config modal are broken due to unexpected JSON structure [see `PR #2124 <https://www.github.com/FlexMeasures/flexmeasures/pull/2124>`_]
* Fix asset context page for asset names containing apostrophes [see `PR #2117 <https://www.github.com/FlexMeasures/flexmeasures/pull/2117>`_]
* Fix removal of unchanged beliefs by comparing per event [see `PR #2150 <https://www.github.com/FlexMeasures/flexmeasures/pull/2150>`_]


v0.32.0 | April 15, 2026
============================

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/v032-flex-config-on-graphs/>`_.

.. warning:: Upgrading to this version requires running ``flexmeasures db upgrade`` (you can create a backup first with ``flexmeasures db-ops dump``).

New features
-------------
* Upgrade graph modal to support flex-config references in plots [see `PR #1926 <https://www.github.com/FlexMeasures/flexmeasures/pull/1926>`_ and `PR #1904 <https://www.github.com/FlexMeasures/flexmeasures/pull/1904>`_]
* Add a button to create forecasts from the sensor page, visible to users with permission to record data on the sensor, and enabled when at least two days of data are present [see `PR #1985 <https://www.github.com/FlexMeasures/flexmeasures/pull/1985>`_]
* Button on sensor page to delete data (by date range and source) [see `PR #2095 <https://www.github.com/FlexMeasures/flexmeasures/pull/2095>`_]
* Support inferring ``soc-at-start`` from configured ``state-of-charge`` sources and fail early when those values are stale or missing near schedule start [see `PR #2026 <https://www.github.com/FlexMeasures/flexmeasures/pull/2026>`_]
* UI support for editing JSON attributes on sensors, assets and accounts [see `PR #2093 <https://www.github.com/FlexMeasures/flexmeasures/pull/2093>`_]
* Support fetching a schedule in a different unit still compatible to the sensor unit [see `PR #1993 <https://www.github.com/FlexMeasures/flexmeasures/pull/1993>`_]
* Support saving state-of-charge schedules to sensors with ``"%"`` unit, using the ``soc-max`` flex-model field as the capacity for unit conversion [see `PR #1996 <https://www.github.com/FlexMeasures/flexmeasures/pull/1996>`_]
* Version headers (for server and API) in API responses [see `PR #2021 <https://www.github.com/FlexMeasures/flexmeasures/pull/2021>`_]
* Support forecasting from a given time in the past, by allowing to specify a ``prior`` belief time in the forecasting API endpoint (as already possible with CLI command) [see `PR #1978 <https://www.github.com/FlexMeasures/flexmeasures/pull/1978>`_]
* Show sensor attributes on sensor page, if not empty [see `PR #2015 <https://www.github.com/FlexMeasures/flexmeasures/pull/2015>`_]
* Separate the ``StorageScheduler``'s tie-breaking preference for a full :abbr:`SoC (state of charge)` from its reported energy costs [see `PR #2023 <https://www.github.com/FlexMeasures/flexmeasures/pull/2023>`_ and `PR #2108 <https://www.github.com/FlexMeasures/flexmeasures/pull/2108>`_]
* Improve asset graph hover interaction with a vertical ruler across subcharts, while keeping hover dots for easier visual tracking [see `PR #2079 <https://www.github.com/FlexMeasures/flexmeasures/pull/2079>`_]
* Improve asset audit log messages for JSON field edits (especially ``sensors_to_show`` and nested flex-config values) [see `PR #2055 <https://www.github.com/FlexMeasures/flexmeasures/pull/2055>`_]

Infrastructure / Support
-------------------------
* Support coupling data sources to accounts, and preserve user ID and account ID references in audit logs and data sources for traceability and compliance [see `PR #2058 <https://www.github.com/FlexMeasures/flexmeasures/pull/2058>`_]
* Stop creating new toy assets when restarting the docker-compose stack [see `PR #2018 <https://www.github.com/FlexMeasures/flexmeasures/pull/2018>`_]
* Migrate from ``pip`` to ``uv`` for dependency management, and from ``make`` to ``poe`` [see `PR #1973 <https://github.com/FlexMeasures/flexmeasures/pull/1973>`_]
* Improve contact information to get in touch with the FlexMeasures community [see `PR #2022 <https://www.github.com/FlexMeasures/flexmeasures/pull/2022>`_]
* Expand audit logging for password life-cycle: password_reset, password_changed and reset_password_instructions_sent events [see `PR #2036 <https://github.com/FlexMeasures/flexmeasures/pull/2036>`_]
* Upgraded some dependencies for security reasons [see `PR #2037 <https://www.github.com/FlexMeasures/flexmeasures/pull/2037>`_]
* Remove unused ``dictdiffer`` dependency after replacing JSON audit-diff logic with internal formatting utilities [see `PR #2055 <https://www.github.com/FlexMeasures/flexmeasures/pull/2055>`_]
* Upgraded dependencies, including sphinx from v8 to v9 [see `PR #2061 <https://www.github.com/FlexMeasures/flexmeasures/pull/2061>`_]
* Improve error logging for various exceptions [see `PR #2045 <https://www.github.com/FlexMeasures/flexmeasures/pull/2045>`_]
* Update agent instructions and workflows to customize the primary entry point and to make the test environment used by agents and by the test workflow identical [see `PR #2066 <https://www.github.com/FlexMeasures/flexmeasures/pull/2066>`_, `PR #1998 <https://www.github.com/FlexMeasures/flexmeasures/pull/1998>`_ and `PR #2068 <https://www.github.com/FlexMeasures/flexmeasures/pull/2068>`_]
* Filter out 404 (Not Found) errors from Sentry reports by default, configurable via ``FLEXMEASURES_DO_NOT_SEND_NOTFOUND_TO_SENTRY`` [see `PR #2071 <https://www.github.com/FlexMeasures/flexmeasures/pull/2071>`_]
* Document scripting with the client and in the CLI [see `PR #2097 <https://www.github.com/FlexMeasures/flexmeasures/pull/2097>`_]
* Document fallback schedule mechanism: explain how 303 (See Other) redirects work for infeasible schedules, with a client-side code example [see `PR #2107 <https://www.github.com/FlexMeasures/flexmeasures/pull/2107>`_]

Bugfixes
-----------
* Fix the Swagger endpoint for fetching a schedule [see `PR #2109 <https://www.github.com/FlexMeasures/flexmeasures/pull/2109>`_]


v0.31.3 | April 11, 2026
============================

Bugfixes
-----------
* Fix regression in upsampling speed [see `PR #2060 <https://www.github.com/FlexMeasures/flexmeasures/pull/2060>`_]
* Fix forecasting with multiple regressors in ``flexmeasures add forecasts`` by combining regressor time series as parallel components [see `PR #2088 <https://www.github.com/FlexMeasures/flexmeasures/pull/2088>`_]
* Fix a bug where ``save_to_db`` could silently drop a changed belief when the prior beliefs in the database happened to be ordered by descending belief time [see `PR #2086 <https://www.github.com/FlexMeasures/flexmeasures/pull/2086>`_]
* Prevent ``save_to_db`` from failing on saving duplicate beliefs in case ``FLEXMEASURES_ALLOW_DATA_OVERWRITE = False`` [see `PR #2059 <https://www.github.com/FlexMeasures/flexmeasures/pull/2059>`_ and `PR #2098 <https://www.github.com/FlexMeasures/flexmeasures/pull/2098>`_]
* Fix :abbr:`DST (Daylight Saving Time)` bug in processing time series segments [see `PR #2069 <https://www.github.com/FlexMeasures/flexmeasures/pull/2069>`_]


v0.31.2 | March 18, 2026
============================

Bugfixes
-----------
* Fix bug with resampling time series of e.g. SoC minima with different belief times for adjacent time slots [see `PR #2012 <https://www.github.com/FlexMeasures/flexmeasures/pull/2012>`_]
* Fix an issue where asset context was accessed in schemas that do not define a ``context`` attribute [see `PR #2014 <https://www.github.com/FlexMeasures/flexmeasures/pull/2014>`_]
* Fix wrap-up forecasting job [see `PR #2011 <https://www.github.com/FlexMeasures/flexmeasures/pull/2011>`_]
* Stop failure in the API endpoint that lists available endpoints (/api/v3_0/) [see `PR #2032 <https://github.com/FlexMeasures/flexmeasures/pull/2032>`_]

Infrastructure / Support
------------------------
* Re-add bcrypt dependency [see `PR #2029 <https://github.com/FlexMeasures/flexmeasures/pull/2029>`_]


v0.31.1 | March 6, 2026
============================

Bugfixes
-----------
* Fix CLI command ``flexmeasures add forecasts`` [see `PR #2007 <https://www.github.com/FlexMeasures/flexmeasures/pull/2007>`_]
* Add missing field documentation for ``aggregate-power`` and ``state-of-charge`` fields, which can be used to reference a sensor on which to record extra scheduling results [see `PR #2003 <https://www.github.com/FlexMeasures/flexmeasures/pull/2003>`_ and `PR #2006 <https://www.github.com/FlexMeasures/flexmeasures/pull/2006>`_]


v0.31.0 | February 28, 2026
============================

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/v031-forecasting-api-annotations/>`_.

.. warning:: As of this version, power schedules will no longer appear flipped (in UI charts) when they are recorded on *consumption* sensors.
             Please note that:

             - Schedules obtained via the dedicated API endpoints for scheduling are not affected by this change!
             - The ``consumption_is_positive`` sensor attribute governs the sign of schedules saved to the database.
               The sign convention of UI charts is to simply match what is in the database.
             - If you inadvertently make use of the `sensor data API endpoint <https://flexmeasures.readthedocs.io/v0.30.3/api/v3_0.html#get--api-v3_0-sensors-id-data>`_ to fetch *schedules*,
               or have reporters that compute reports on *schedules*, rather than on *measurements*, be advised that you may experience flipped results.
               You may need to adjust your client-side code or reporter configuration accordingly.
               (Updating a reporter configuration automatically leads to a fresh data source for the saved time series.)
             - Finally, if you maintain a plugin with a custom ``Scheduler`` class that returns time series to be saved on power sensors, we recommend incrementing the version of the ``Scheduler`` class.
               This will yield a fresh data source for new schedules and allow you to discriminate your flipped schedules, which, for instance, will make it easier to flip back the historical schedules if you later want to.

.. warning:: Upgrading to this version requires running ``flexmeasures db upgrade`` (you can create a backup first with ``flexmeasures db-ops dump``).

New features
-------------
* New API endpoints to create annotations for accounts, assets, and sensors: `[POST] /annotations/accounts/(id) <api/v3_0.html#post--api-v3_0-annotations-accounts-id>`_, `[POST] /annotations/assets/(id) <api/v3_0.html#post--api-v3_0-annotations-assets-id>`_ and `[POST] /annotations/sensors/(id) <api/v3_0.html#post--api-v3_0-annotations-sensors-id>`_ [see `PR #1968 <https://github.com/FlexMeasures/flexmeasures/pull/1968>`_]
* New forecasting API endpoints, and all timing parameters in forecasting CLI got sensible defaults for ease of use `[POST] /sensors/(id)/forecasts/trigger <api/v3_0.html#post--api-v3_0-sensors-id-forecasts-trigger>`_ and `[GET] /sensors/(id)/forecasts/(uuid) <api/v3_0.html#get--api-v3_0-sensors-id-forecasts-uuid>`_ to forecast sensor data [see `PR #1813 <https://www.github.com/FlexMeasures/flexmeasures/pull/1813>`_, `PR #1823 <https://www.github.com/FlexMeasures/flexmeasures/pull/1823>`_, `PR #1917 <https://www.github.com/FlexMeasures/flexmeasures/pull/1917>`_ and `PR #1982 <https://www.github.com/FlexMeasures/flexmeasures/pull/1982>`_]
* Improve CSV upload validation by inferring the intended base resolution even when data contains valid gaps, instead of requiring perfectly regular timestamps [see `PR #1918 <https://www.github.com/FlexMeasures/flexmeasures/pull/1918>`_]
* Support setting a resolution when triggering a schedule via the API or CLI [see `PR #1857 <https://www.github.com/FlexMeasures/flexmeasures/pull/1857>`_]
* Support variable peak pricing and changes in commitment baselines [see `PR #1835 <https://www.github.com/FlexMeasures/flexmeasures/pull/1835>`_]
* Support storing the aggregate power schedule [see `PR #1736 <https://www.github.com/FlexMeasures/flexmeasures/pull/1736>`_]
* Make listing public assets on account page optional [see `PR #1872 <https://www.github.com/FlexMeasures/flexmeasures/pull/1872>`_]
* Step-by-step replay in the UI, using the **n** key to go to the **n**\ ext time step [see `PR #1898 <https://www.github.com/FlexMeasures/flexmeasures/pull/1898>`_]
* Support changing a sensor's timezone in the UI [see `PR #1900 <https://www.github.com/FlexMeasures/flexmeasures/pull/1900>`_]
* Improved the UX for creating sensors, clicking on ``Enter`` now validates and creates a sensor [see `PR #1876 <https://www.github.com/FlexMeasures/flexmeasures/pull/1876>`_]
* Show zero values in bar charts even though they have 0 area [see `PR #1932 <https://www.github.com/FlexMeasures/flexmeasures/pull/1932>`_ and `PR #1936 <https://www.github.com/FlexMeasures/flexmeasures/pull/1936>`_]
* Added ``root`` and ``depth`` fields to the `[GET] /assets` endpoint for listing assets, to allow selecting descendants of a given root asset up to a given depth [see `PR #1874 <https://www.github.com/FlexMeasures/flexmeasures/pull/1874>`_]
* Support creating schedules with only information known prior to some time, now also via the CLI (the API already supported it) [see `PR #1871 <https://www.github.com/FlexMeasures/flexmeasures/pull/1871>`_]
* Added capability to update an asset's parent from the UI [`PR #1957 <https://www.github.com/FlexMeasures/flexmeasures/pull/1957>`_]
* Add ``fields`` param to the asset-listing endpoints, to save bandwidth in response data [see `PR #1884 <https://www.github.com/FlexMeasures/flexmeasures/pull/1884>`_]


  .. note:: For backwards-compatibility, the new ``fields`` parameter will only be fully active, i.e. also returning less fields per default, in v0.32. Set ``FLEXMEASURES_API_SUNSET_ACTIVE=True`` to test the full effect now.

* Allow testing out the scheduling CLI without saving anything, using ``flexmeasures add schedule --dry-run`` [see `PR #1892 <https://www.github.com/FlexMeasures/flexmeasures/pull/1892>`_]
* Allow unsupported ``flex-context`` or ``flex-model`` fields to be shown in the UI editors (they will be un-editable) [see `PR #1915 <https://www.github.com/FlexMeasures/flexmeasures/pull/1915>`_]
* Add back save buttons to both ``flex-context`` and ``flex-model`` UI editors [see `PR #1916 <https://www.github.com/FlexMeasures/flexmeasures/pull/1916>`_]
* Add a documentation section on the concept of ``Commitments`` [see `PR #1849 <https://www.github.com/FlexMeasures/flexmeasures/pull/1849>`_]
* Add resolution column to sensors list on asset context page [see `PR #1986 <https://www.github.com/FlexMeasures/flexmeasures/pull/1986>`_]

Infrastructure / Support
------------------------
* Upgraded dependencies [see `PR #1847 <https://www.github.com/FlexMeasures/flexmeasures/pull/1847>`_]
* End support for Python3.9 [see `PR #1965 <https://www.github.com/FlexMeasures/flexmeasures/pull/1965>`_]
* Improve general description on SwaggerDocs page and add three settings for hosts: FLEXMEASURES_SUPPORT_PAGE, FLEXMEASURES_SIGNUP_PAGE and FLEXMEASURES_TOS_PAGE [see `PR #1851 <https://www.github.com/FlexMeasures/flexmeasures/pull/1851>`_ and `PR #1889 <https://www.github.com/FlexMeasures/flexmeasures/pull/1889>`_]
* Allow plugins to register forecasters [see `PR #1863 <https://www.github.com/FlexMeasures/flexmeasures/pull/1863>`_]
* Support setting a ``custom-scheduler`` by name [see `PR #1924 <https://www.github.com/FlexMeasures/flexmeasures/pull/1924>`_]
* Allow plugin schedulers to skip saving any sensor data, while still making their results retrievable [see `PR #1933 <https://www.github.com/FlexMeasures/flexmeasures/pull/1933>`_]
* Migrated JSON fields to JSONB, so they can be used to look up sensors, attributes, sources [see `PR #1867 <https://www.github.com/FlexMeasures/flexmeasures/pull/1867>`_]
* Use ``flexmeasures jobs stats`` to show statistics of the job queueing system [see `PR #1838 <https://www.github.com/FlexMeasures/flexmeasures/pull/1838>`_]
* Less verbose error logs given common HTTP requests such as those leading to 404 (Not Found) responses [see `PR #1883 <https://www.github.com/FlexMeasures/flexmeasures/pull/1883>`_]
* Refactor base.html template from 1500 to ~300 lines [see `PR #1868 <https://www.github.com/FlexMeasures/flexmeasures/pull/1868>`_]
* 2FA UX: Hide rescue form by default & improve main message [see `PR #1875 <https://www.github.com/FlexMeasures/flexmeasures/pull/1875>`_]
* Add extra security layer to check for breached passwords [see `PR #1919 <https://www.github.com/FlexMeasures/flexmeasures/pull/1919>`_]
* Support and document data container in docker compose stack better [see `PR #1790 <https://www.github.com/FlexMeasures/flexmeasures/pull/1790>`_]
* Improve reported test coverage by including doctests and bringing back CLI tests to GitHub Actions [see `PR #1914 <https://www.github.com/FlexMeasures/flexmeasures/pull/1914>`_ and `PR #778 <https://www.github.com/FlexMeasures/flexmeasures/pull/778>`_, respectively]
* Add DEFAULT_DATASOURCE_TYPES and use it in CLI and status page [see `PR #1938 <https://www.github.com/FlexMeasures/flexmeasures/pull/1938>`_]
* Fix README badges [see `PR #1913 <https://www.github.com/FlexMeasures/flexmeasures/pull/1913>`_]
* Allow seeing complete datetimes in the audit log [see `PR #1949 <https://www.github.com/FlexMeasures/flexmeasures/pull/1949>`_]
* Add latest dependabot alert suggestions [see `PR #1959 <https://www.github.com/FlexMeasures/flexmeasures/pull/1959>`_]
* Add standardized GitHub Copilot agent environment setup file for consistent development environment across agent sessions [see `PR #1962 <https://www.github.com/FlexMeasures/flexmeasures/pull/1962>`_, `PR #1963 <https://www.github.com/FlexMeasures/flexmeasures/pull/1963>`_ and `PR #1964 <https://www.github.com/FlexMeasures/flexmeasures/pull/1964>`_]

Bugfixes
-----------
* Fix: schedules are no longer saved upside down [see `PR #1348 <https://www.github.com/FlexMeasures/flexmeasures/pull/1348>`_]
* Fix: visiting the job page for any forecasting job led to a server error ("Object of type datetime is not JSON serializable"), by storing serialized kwargs in forecasting job meta [see `PR #1990 <https://www.github.com/FlexMeasures/flexmeasures/pull/1990>`_]
* Fix: flex-context dialogue is empty when flex-context has two booleans with the same value [see `PR #1907 <https://www.github.com/FlexMeasures/flexmeasures/pull/1907>`_]
* Bring back the ability to show (timed) annotations on the sensor page, and add some color highlighting, too, while we're at it [see `PR #1967 <https://www.github.com/FlexMeasures/flexmeasures/pull/1967>`_]
* Fixed toast notification display on the sensor detail upload form [see `PR #1921 <https://www.github.com/FlexMeasures/flexmeasures/pull/1921>`_]
* Fix: return validation errors instead of database errors for API/CLI fields that map to database objects [see `PR #1923 <https://www.github.com/FlexMeasures/flexmeasures/pull/1923>`_]
* Correct field documentation for flex-config fields that strictly allow sensor references [see `PR #1951 <https://www.github.com/FlexMeasures/flexmeasures/pull/1951>`_]
* Have the ``StorageScheduler`` correctly combine multiple sessions targeting the same sensor [see `PR #1948 <https://www.github.com/FlexMeasures/flexmeasures/pull/1948>`_]
* Mutate job state when running ``flexmeasures jobs run-job <job ID>`` [see `PR #1929 <https://www.github.com/FlexMeasures/flexmeasures/pull/1929>`_ and `PR #1930 <https://www.github.com/FlexMeasures/flexmeasures/pull/1930>`_]
* Prevent inplace operation when using ``simplify_index`` [see `PR #1931 <https://www.github.com/FlexMeasures/flexmeasures/pull/1931>`_]
* Fix API tests failing with 401 UNAUTHORIZED when run in isolation by properly setting Flask-Security's ``fs_authn_via`` attribute in the ``requesting_user`` fixture [see `PR #1960 <https://www.github.com/FlexMeasures/flexmeasures/pull/1960>`_]
* Fix ReadTheDocs build pipeline [see `PR #1972 <https://www.github.com/FlexMeasures/flexmeasures/pull/1972>`_]


v0.30.3 | January 12, 2026
============================

Bugfixes
-----------
* Fix graphs & KPI data failing to load when daily KPIs are configured for the asset [see `PR #1909 <https://www.github.com/FlexMeasures/flexmeasures/pull/1909>`_]
* Fix ``delete-beliefs`` CLI command to correctly apply the ``--source`` filter when deleting beliefs, preventing unintended removal of beliefs from other sources [see `PR #1903 <https://www.github.com/FlexMeasures/flexmeasures/pull/1903>`_]
* Fix concatenation of DataFrames with mixed-order index level when dropping unchanged beliefs, which could cause saving data to fail in rare cases of running ``flexmeasures add report`` [see `PR #1905 <https://www.github.com/FlexMeasures/flexmeasures/pull/1905>`_]


v0.30.2 | January 6, 2026
============================

Bugfixes
-----------
* Make ``soc-usage`` & ``soc-gain`` fields editable again in the UI [see `PR #1860 <https://www.github.com/FlexMeasures/flexmeasures/pull/1860>`_]
* New sensors created through the API and UI get the server timezone rather than :abbr:`UTC (Coordinated Universal Time)` [see `PR #1894 <https://www.github.com/FlexMeasures/flexmeasures/pull/1894>`_]
* Correctly derive the shared unit in charts showing multiple temperature sensors [see `PR #1890 <https://www.github.com/FlexMeasures/flexmeasures/pull/1890>`_]
* Prevent duplicate forecasts from being saved when re-running the forecasting pipeline within the same resolution window by preserving the non-floored ``belief_time`` using a new ``save_belief_time`` field [see `PR #1853 <https://github.com/FlexMeasures/flexmeasures/pull/1853>`_]
* Keep around finished forecasting jobs just as long as finished scheduling jobs (configurable through the ``FLEXMEASURES_PLANNING_TTL`` config setting) [see `PR #1870 <https://github.com/FlexMeasures/flexmeasures/pull/1870>`_]


v0.30.1 | December 9, 2025
============================

Bugfixes
-----------
* Greatly reduce the number of various deprecation warnings when dealing with time series data [see `PR #1858 <https://www.github.com/FlexMeasures/flexmeasures/pull/1858>`_]


v0.30.0 | December 2, 2025
============================

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/v030-forecasting-revamped/>`_.

.. warning:: If you make use of ``flexmeasures add report`` with the ``--start-offset`` and/or ``--end-offset`` options (for instance, in a cron job), please check whether the report period logged by the CLI command still fits your use case.
             Your offsets may need to be adjusted in relation to your ``FLEXMEASURES_TIMEZONE`` config setting (its offset with respect to :abbr:`UTC (Coordinated Universal Time)`).

.. warning:: Upgrading to this version requires running ``flexmeasures db upgrade`` (you can create a backup first with ``flexmeasures db-ops dump``) and ``flexmeasures add initial-structure``.


New features
-------------
* Improve ``flexmeasures add forecasts`` CLI command with clearer success and error messages when creating jobs or beliefs [see `PR #1822 <https://github.com/FlexMeasures/flexmeasures/pull/1822>`_]
* Major overhaul of ``flexmeasures add forecasts`` (use the ``--help`` option to learn more) [see `PR #1546 <https://github.com/FlexMeasures/flexmeasures/pull/1546>`_, `PR #1744 <https://github.com/FlexMeasures/flexmeasures/pull/1744>`_ and `PR #1834 <https://github.com/FlexMeasures/flexmeasures/pull/1834>`_]
* The new ``commitments`` field in the ``flex-context`` can be used to specify previous commitments (e.g. market positions) that the scheduler needs to take into account [see `PR #1754 <https://github.com/FlexMeasures/flexmeasures/pull/1754>`_ and `PR #1793 <https://github.com/FlexMeasures/flexmeasures/pull/1793>`_]
* Many more field descriptions in Swagger, including flex-model and flex-context fields [see `PR #1777 <https://www.github.com/FlexMeasures/flexmeasures/pull/1777>`_ and `PR #1841 <https://www.github.com/FlexMeasures/flexmeasures/pull/1841>`_]
* Maps auto-zoom to cover the asset portfolio visible to the user, with fresh users prompted to pan to their own location when adding their first asset [see `PR #1644 <https://www.github.com/FlexMeasures/flexmeasures/pull/1644>`_]
* Sticky replay button for asset and sensor pages [see `PR #1739 <https://github.com/FlexMeasures/flexmeasures/pull/1739>`_]
* The ``flexmeasures delete beliefs``, ``flexmeasures delete nan-beliefs`` and ``flexmeasures delete unchanged-beliefs`` CLI commands now support limiting the action to a given set of data sources [see `PR #1770 <https://www.github.com/FlexMeasures/flexmeasures/pull/1770>`_]
* Let consultants see client assets on dashboard and group by account [see `PR #1763 <https://github.com/FlexMeasures/flexmeasures/pull/1763>`_]
* More explicitly represent the unit of sensors that record dimensionless data [see `PR #1802 <https://github.com/FlexMeasures/flexmeasures/pull/1802>`_]
* Allow modifying asset trees with the CLI using ``flexmeasures edit transfer-parenthood`` [see `PR #1773 <https://github.com/FlexMeasures/flexmeasures/pull/1773>`_]
* Expanded the sorting columns of "latest jobs" table [see `PR #1821 <https://github.com/FlexMeasures/flexmeasures/pull/1821>`_]
* Let users specify the unit, which uploaded data is based on [see `PR #1836 <https://github.com/FlexMeasures/flexmeasures/pull/1836>`_]
* Allow to keep legend combined below graphs, even with many plots (useful on narrow screens) [see `PR #1816 <https://github.com/FlexMeasures/flexmeasures/pull/1816>`_]

Infrastructure / Support
------------------------
* Upgraded dependencies [see `PR #1752 <https://www.github.com/FlexMeasures/flexmeasures/pull/1752>`_, `PR #1820 <https://www.github.com/FlexMeasures/flexmeasures/pull/1820>`_ and `PR #1842 <https://www.github.com/FlexMeasures/flexmeasures/pull/1842>`_]
* Speed up data searches by refactoring our filter for selecting data from the latest version of a data generating model [see `PR #1698 <https://github.com/FlexMeasures/flexmeasures/pull/1698>`_]
* Add new tutorial for PV curtailment and multi-asset scheduling [see `PR #1804 <https://github.com/FlexMeasures/flexmeasures/pull/1804>`_ and `PR #1846 <https://github.com/FlexMeasures/flexmeasures/pull/1846>`_]
* Drop need for .env file in favour of more adaptation of flexmeasures.cfg config file [see `PR #1759 <https://github.com/FlexMeasures/flexmeasures/pull/1759>`_]
* Support saving beliefs with a ``belief_horizon`` in the ``AggregatorReporter`` [see `PR #1735 <https://www.github.com/FlexMeasures/flexmeasures/pull/1735>`_]
* Support skipping a ``PandasReporter`` transformation if any of its (keyword) arguments has no data [see `PR #1669 <https://www.github.com/FlexMeasures/flexmeasures/pull/1669>`_]
* Assets now have an `external_id` field so data from external sources can be linked to the right FlexMeasures asset in custom integrations [see `PR #1774 <https://www.github.com/FlexMeasures/flexmeasures/pull/1774>`_ and `PR #1806 <https://www.github.com/FlexMeasures/flexmeasures/pull/1806>`_]
* Save buttons in UI editors (flex-model, flex-context and data dashboards) [see `PR #1764 <https://www.github.com/FlexMeasures/flexmeasures/pull/1764>`_]
* Improve performance of the endpoint profiler and support configuration using the new ``FLEXMEASURES_PROFILER_CONFIG`` setting [see `PR #1799 <https://www.github.com/FlexMeasures/flexmeasures/pull/1799>`_]
* Use ``SimpleWorker`` instead of fork-based ``Worker`` on macOS to prevent segmentation faults when running ``flexmeasures jobs run-worker`` for development purposes on macOS [see `PR #1818 <https://github.com/FlexMeasures/flexmeasures/pull/1818>`_]
* Move flex model UI schema to server side [see `PR #1830 <https://github.com/FlexMeasures/flexmeasures/pull/1830>`_]
* Fewer version details in OpenAPI specs, to make pre-commit step complain less [see `PR #1845 <https://github.com/FlexMeasures/flexmeasures/pull/1845>`_]

Bugfixes
-----------
* Fix unit conversion when scheduling a storage asset that deals with power sensors recording data in kWh units [see `PR #1784 <https://github.com/FlexMeasures/flexmeasures/pull/1784>`_]
* Fix interpretation of ``--start-offset`` and ``--end-offset`` options in ``flexmeasures add report`` [see `PR #1758 <https://github.com/FlexMeasures/flexmeasures/pull/1758>`_]
* Let users search for flex context sensors on whole site tree again [see `PR #1826 <https://github.com/FlexMeasures/flexmeasures/pull/1826>`_]
* Fix unintended date range hopping, a UI bug where date ranges set in URL parameters would be overridden by the user's previously selected date range (a session variable) [see `PR #1821 <https://github.com/FlexMeasures/flexmeasures/pull/1821>`_]
* Fix off-center map markers [see `PR #1840 <https://github.com/FlexMeasures/flexmeasures/pull/1840>`_]
* Resolved a crash in the "latest jobs" table when sorting was applied, and corrected a typo in the Jobs API Swagger UI documentation [see `PR #1821 <https://github.com/FlexMeasures/flexmeasures/pull/1821>`_]
* Enhance dates on UI(sensor page) to be human friendly when representing future dates [see `PR #1832 <https://github.com/FlexMeasures/flexmeasures/pull/1832>`_]
* Fix spinner not disappearing on the asset graph page [see `PR #1831 <https://github.com/FlexMeasures/flexmeasures/pull/1831>`_]
* Fix links to API endpoint docs in Sphinx documentation [see `PR #1843 <https://github.com/FlexMeasures/flexmeasures/pull/1843>`_]


v0.29.1 | November 5, 2025
============================

Bugfixes
-----------
* Support different but still compatible units in time series segments of variable quantities [see `PR #1792 <https://www.github.com/FlexMeasures/flexmeasures/pull/1792>`_]
* Fix account and `/assets/owned_by` pages rendering, giving them asset icons [see `PR #1772 <https://github.com/FlexMeasures/flexmeasures/pull/1772>`_]
* Fix bug when sending one sensor in flex-model when triggering schedule on asset [see `PR #1795 <https://github.com/FlexMeasures/flexmeasures/pull/1795>`_]
* Allow consultants to view client users [see `PR #1755 <https://www.github.com/FlexMeasures/flexmeasures/pull/1755>`_]
* Fix bug where removed flex-model fields don't show up under the dropdown for new fields, except after a page refresh [see `PR #1775 <https://www.github.com/FlexMeasures/flexmeasures/pull/1775>`_]
* Fix bug in displaying user audit log (incl. expanding its API schema) [see `PR #1779 <https://github.com/FlexMeasures/flexmeasures/pull/1779>`_]
* Support flex-context prices with SI-prefixed currencies (e.g. kEUR) [see `PR #1844 <https://github.com/FlexMeasures/flexmeasures/pull/1844>`_]


v0.29.0 | October 14, 2025
============================

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/v029-flex-model-swaggerui/>`_.

.. warning:: Upgrading to this version requires running ``flexmeasures db upgrade`` (you can create a backup first with ``flexmeasures db-ops dump``).

New features
-------------
* Added a UI editor (form modal) to edit an asset's flex-model [see `PR #1429 <https://github.com/FlexMeasures/flexmeasures/pull/1429>`_ and `PR #1565 <https://github.com/FlexMeasures/flexmeasures/pull/1565>`_]
* New CLI command for scheduling, with full flex-context and flex-model support as well as the option to set your scheduler class [see `PR #1713 <https://github.com/FlexMeasures/flexmeasures/pull/1713>`_]
* Full coverage of flex-context fields in the UI editor [see `PR #1689 <https://www.github.com/FlexMeasures/flexmeasures/pull/1689>`_]
* Touch up the KPI cards [see `PR #1731 <https://www.github.com/FlexMeasures/flexmeasures/pull/1731>`_]
* Touch up asset context page [see `PR #1732 <https://www.github.com/FlexMeasures/flexmeasures/pull/1732>`_]
* Allow ``PandasReporter`` configurations to skip a transformation in case any of the transformation ``args`` or ``kwargs`` is missing all data [see `PR #1717 <https://www.github.com/FlexMeasures/flexmeasures/pull/1717>`_]
* The ``flexmeasures delete unchanged-beliefs`` CLI command now supports limiting the action to a given period [see `PR #1720 <https://www.github.com/FlexMeasures/flexmeasures/pull/1720>`_]

Infrastructure / Support
------------------------
* Migrate data for the ``flex-model`` of an asset to a dedicated column in the database table for assets [see `PR #1429 <https://github.com/FlexMeasures/flexmeasures/pull/1429>`_]
* Updated dependencies [see `PR #1707 <https://www.github.com/FlexMeasures/flexmeasures/pull/1707>`_]
* Upgraded Docker Image Ubuntu 24, which uses Python 3.12 [see `PR #1723 <https://www.github.com/FlexMeasures/flexmeasures/pull/1723>`_]
* Include finished and canceled jobs in the overview printed by the CLI command ``flexmeasures jobs show-queues`` [see `PR #1712 <https://github.com/FlexMeasures/flexmeasures/pull/1712>`_]
* Improved flex-context modal UI and UI-backend functionalities&structure [see `PR #1704 <https://github.com/FlexMeasures/flexmeasures/pull/1704>`_]
* Removed the use of ``consumption_price_sensor`` from the ``ProcessScheduler`` and replaced with now mandatory ``consumption_price`` in the ``flex-context`` [see `PR #1729 <https://github.com/FlexMeasures/flexmeasures/pull/1729>`_]
* Removed obsolete UI view [see `PR #1743 <https://github.com/FlexMeasures/flexmeasures/pull/1743>`_]


Bugfixes
-----------
* Changed 422 response for asset PATCH endpoint to the format also used elsewhere [see `PR #1722 <https://github.com/FlexMeasures/flexmeasures/pull/1722>`_]
* Fix UI flex-context editor for flex-contexts with boolean fields (that were set through the API) [see `PR #1733 <https://www.github.com/FlexMeasures/flexmeasures/pull/1733>`_]
* Fix floating spinner on asset graphs page [see `PR #1738 <https://www.github.com/FlexMeasures/flexmeasures/pull/1738>`_]
* Make monitoring tasks & users robust against db issues [see `PR #1715 <https://www.github.com/FlexMeasures/flexmeasures/pull/1715>`_]


v0.28.2 | October 3, 2025
============================

Bugfixes
-----------
* Fix horizons in UI chart tooltips [see `PR #1730 <https://www.github.com/FlexMeasures/flexmeasures/pull/1730>`_]
* Fix UI chart for Charge Point sessions [see `PR #1699 <https://www.github.com/FlexMeasures/flexmeasures/pull/1699>`_]
* Fix two audit logs in the sensor API, which were not committed to db [see `PR #1721 <https://github.com/FlexMeasures/flexmeasures/pull/1721>`_]


v0.28.1 | September 18, 2025
============================

Bugfixes
-----------
* Fix schema validation in ``PATCH /assets/(id)`` [see `PR #1711 <https://www.github.com/FlexMeasures/flexmeasures/pull/1711>`_]
* Fixed example values for peak pricing and improved error message for incompatible price units set in the ``flex-context`` [see `PR #1710 <https://github.com/FlexMeasures/flexmeasures/pull/1710>`_]


v0.28.0 | September 10, 2025
============================

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/v028-daily-kpis/>`_.

.. warning:: Upgrading to this version requires running ``flexmeasures db upgrade`` (you can create a backup first with ``flexmeasures db-ops dump``).
             This upgrade may take a few minutes, depending on how much time series data you have in your database (the data will be reindexed).

New features
-------------
* Display KPIs for asset sensors with daily event resolution [see `PR #1608 <https://github.com/FlexMeasures/flexmeasures/pull/1608>`_, `PR #1634 <https://github.com/FlexMeasures/flexmeasures/pull/1634>`_ and `PR #1656 <https://github.com/FlexMeasures/flexmeasures/pull/1656>`_]
* Ability to add users via API (POST /users) and in the UI (from an account page) [See `PR #1678 <https://github.com/FlexMeasures/flexmeasures/pull/1678>`_]
* Improved timestamp on sensor detail page to be more friendly [see `PR #1632 <https://www.github.com/FlexMeasures/flexmeasures/pull/1632>`_]
* Asset types support: new API endpoint (`GET /assets/types`), better docs and fix CLI command ``flexmeasures show asset-types`` [see `PR #1663 <https://github.com/FlexMeasures/flexmeasures/pull/1663>`_]
* Add ``--combine-legend`` option to flexmeasures show chart. When used, all legends are combined and displayed at the bottom of the chart. If not used (default = False), each chart will display its own separate legend (as on the asset page) [see `PR #1696 <https://github.com/FlexMeasures/flexmeasures/pull/1696>`_]
* Add support for using Swagger to generate API documentation [see `PR #1703 <https://github.com/FlexMeasures/flexmeasures/pull/1703>`_]

Infrastructure / Support
------------------------
* Upgraded dependencies [see `PR #1616 <https://www.github.com/FlexMeasures/flexmeasures/pull/1616>`_, `PR #1672 <https://www.github.com/FlexMeasures/flexmeasures/pull/1672>`_, `PR #1668 <https://www.github.com/FlexMeasures/flexmeasures/pull/1668>`_ and `PR #1690 <https://www.github.com/FlexMeasures/flexmeasures/pull/1690>`_]
* Removed support for Python3.8 [see `PR #1615 <https://www.github.com/FlexMeasures/flexmeasures/pull/1615>`_]
* Better support for using ``Sensor`` objects as dictionary keys [see `PR #1650 <https://www.github.com/FlexMeasures/flexmeasures/pull/1650>`_]
* Removed obsolete API blueprint for play mode and underlying backup file-based functionality [see `PR #1622 <https://www.github.com/FlexMeasures/flexmeasures/pull/1622>`_ and `PR #1630 <https://www.github.com/FlexMeasures/flexmeasures/pull/1630>`_]
* Faster data loading for the UI by vectorization of dictionary representations of sources and sensors, and of epoch conversion [see `PR #1641 <https://www.github.com/FlexMeasures/flexmeasures/pull/1641>`_]
* Refactor: Remove clunky calls to the API from within the UI view code [see `PR #1683 <https://github.com/FlexMeasures/flexmeasures/pull/1683>`_]
* Compress chart data sent to the UI charts [see `PR #1645 <https://github.com/FlexMeasures/flexmeasures/pull/1645>`_ and `PR #1691 <https://github.com/FlexMeasures/flexmeasures/pull/1691>`_]
* Better representation of changes in JSON structures in audit logs [see `PR #1700 <https://www.github.com/FlexMeasures/flexmeasures/pull/1700>`_]

Bugfixes
-----------
* Fixed usage of slow query for status page [see `PR #1638 <https://www.github.com/FlexMeasures/flexmeasures/pull/1638>`_]
* Fix editing of public assets in the UI [see `PR #1636 <https://www.github.com/FlexMeasures/flexmeasures/pull/1636>`_]
* Fix issue with :abbr:`DST (Daylight Saving Time)` transitions when processing variable quantities using the time series specification format, in flex-contexts and/or flex-models [see `PR #1681 <https://www.github.com/FlexMeasures/flexmeasures/pull/1681>`_]
* Add audit log entries when creating sensors, assets and accounts via the CLI [see `PR #1623 <https://www.github.com/FlexMeasures/flexmeasures/pull/1623>`_]


v0.27.4 | August 27, 2025
============================

Bugfixes
-----------
* Fix ``flexmeasures show reporters`` and ``flexmeasures show schedulers`` [see `PR #1674 <https://github.com/FlexMeasures/flexmeasures/pull/1674>`_]
* Show job information again on the job page on rq-dashboard, for scheduling jobs that set a specific ``belief_time`` and/or ``resolution`` [see `PR #1670 <https://github.com/FlexMeasures/flexmeasures/pull/1670>`_]


v0.27.3 | August 19, 2025
============================

Bugfixes
-----------
* Fix the time window in the UI from being replaced with :abbr:`NaN (not a number)` values when refreshing the asset graphs page [see `PR #1667 <https://github.com/FlexMeasures/flexmeasures/pull/1667>`_]
* Fix scheduling storage devices within a single time step [see `PR #1619 <https://github.com/FlexMeasures/flexmeasures/pull/1619>`_]


v0.27.2 | August 13, 2025
============================

Bugfixes
-----------
* Resolve issue where concatenating sensor data from updated reporters leads to a :abbr:`NaN (not a number)` source and crashing the asset graphs page [see `PR #1660 <https://github.com/FlexMeasures/flexmeasures/pull/1660>`_]

Infrastructure / Support
------------------------
* Faster data loading for the UI by caching dictionary representations of sources and sensors [see `PR #1647 <https://www.github.com/FlexMeasures/flexmeasures/pull/1647>`_]
* Modify a query to speed up a data availability check for forecasting [see `PR #1658 <https://github.com/FlexMeasures/flexmeasures/pull/1658>`_]


v0.27.1 | August 11, 2025
============================

Bugfixes
-----------
* Flex-context price sensors can have any shared unit [see `PR #1628 <https://github.com/FlexMeasures/flexmeasures/pull/1628>`_]
* Fix a few UI grievances in asset creation, esp. child assets [see `PR #1629 <https://github.com/FlexMeasures/flexmeasures/pull/1629>`_]
* Fix updating the URL query parameters upon date selection in the UI of servers in play mode [see `PR #1649 <https://github.com/FlexMeasures/flexmeasures/pull/1649>`_]

Infrastructure / Support
------------------------
* Automate release process to PyPI [see `PR #1657 <https://github.com/FlexMeasures/flexmeasures/pull/1657>`_]


v0.27.0 | July 20, 2025
============================

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/v027-multi-asset-and-2fa/>`_.

.. note::  Preparatory warning: The following release will not support Python 3.8 anymore.

.. warning:: Upgrading to this version requires running ``flexmeasures db upgrade`` (you can create a backup first with ``flexmeasures db-ops dump``).

New features
-------------
* New API endpoint `[POST] /assets/(id)/schedules/trigger <api/v3_0.html#post--api-v3_0-assets-id-schedules-trigger>`_ to schedule a site with multiple flexible devices [see `PR #1065 <https://github.com/FlexMeasures/flexmeasures/pull/1065/>`_]
* Add form to upload sensor data to the database [see `PR #1481 <https://github.com/FlexMeasures/flexmeasures/pull/1481>`_, `PR #1573 <https://github.com/FlexMeasures/flexmeasures/pull/1573>`_, `PR #1583 <https://github.com/FlexMeasures/flexmeasures/pull/1583>`_, `PR #1585 <https://github.com/FlexMeasures/flexmeasures/pull/1585>`_, `PR #1588 <https://github.com/FlexMeasures/flexmeasures/pull/1588>`_ and `PR #1590 <https://github.com/FlexMeasures/flexmeasures/pull/1590>`_]
* Improved the UX for creating child-assets and sensors in the UI [see `PR #1605 <https://github.com/FlexMeasures/flexmeasures/pull/1605>`_]
* Added :abbr:`2FA (two-factor authentication)` support for email and one time recovery, and also added ``_macros.html`` for UI components [see `PR #1555 <https://github.com/FlexMeasures/flexmeasures/pull/1555>`_, `PR #1564 <https://github.com/FlexMeasures/flexmeasures/pull/1564>`_ and `PR #1562 <https://github.com/FlexMeasures/flexmeasures/pull/1562>`_]
* Give consultants more permissions, so they can edit their client's accounts, assets and sensors. Also add test cases to check if these permissions work as expected [see `PR #1539 <https://github.com/FlexMeasures/flexmeasures/pull/1539>`_ and `PR #1550 <https://github.com/FlexMeasures/flexmeasures/pull/1550>`_]
* Allow editing users in the UI [see `PR #1502 <https://github.com/FlexMeasures/flexmeasures/pull/1502>`_]
* Scheduling job descriptions on the tasks page (RQ Dashboard) shows the whole flex-model and flex-context, including any server-side configuration of e.g. capacities [see `PR #1579 <https://github.com/FlexMeasures/flexmeasures/pull/1579>`_ and `PR #1601 <https://github.com/FlexMeasures/flexmeasures/pull/1601>`_]
* Smarter date range navigation [see `PR #1531 <https://github.com/FlexMeasures/flexmeasures/pull/1531>`_]
* Smarter toast notifications [see `PR #1530 <https://github.com/FlexMeasures/flexmeasures/pull/1530>`_]
* Move various warnings to toast notifications [see `PR #1529 <https://github.com/FlexMeasures/flexmeasures/pull/1529>`_]
* Document how to set a parent asset when creating an asset through the API, and show parent assets in ``flexmeasures show account`` [see `PR #1533 <https://github.com/FlexMeasures/flexmeasures/pull/1533>`_ and `PR #974 <https://github.com/FlexMeasures/flexmeasures/pull/974>`_]
* Add ``flexmeasures show assets`` CLI command for listing public assets and option ``--account <account-id>`` to list assets owned by a specific account [see `PR #1536 <https://github.com/FlexMeasures/flexmeasures/pull/1536>`_]
* Add ``flexmeasures jobs run-job`` CLI command to run a single job [see `PR #1602 <https://github.com/FlexMeasures/flexmeasures/pull/1602>`_]
* Add toggle to show sensor statistics based on selected date range [see `PR #1535 <https://github.com/FlexMeasures/flexmeasures/pull/1535>`_, `PR #1543 <https://github.com/FlexMeasures/flexmeasures/pull/1543>`_ and `PR #1589 <https://github.com/FlexMeasures/flexmeasures/pull/1589>`_]
* Scale sensor data to the lowest unit on graphs with multiple sensors and same dimension [see `PR #1534 <https://github.com/FlexMeasures/flexmeasures/pull/1534>`_ and `PR #1544 <https://github.com/FlexMeasures/flexmeasures/pull/1544>`_]
* Group statistics on the UI's sensor page by data source ID, and show the description and ID of each data source [see `PR #1548 <https://github.com/FlexMeasures/flexmeasures/pull/1548>`_]

Infrastructure / Support
------------------------
* Upgraded dependencies [see `PR #1450 <https://www.github.com/FlexMeasures/flexmeasures/pull/1450>`_, `PR #1527 <https://www.github.com/FlexMeasures/flexmeasures/pull/1527>`_, `PR #1532 <https://www.github.com/FlexMeasures/flexmeasures/pull/1532>`_, `PR #1567 <https://www.github.com/FlexMeasures/flexmeasures/pull/1567>`_, `PR #1611 <https://www.github.com/FlexMeasures/flexmeasures/pull/1611>`_ and `PR #1613 <https://www.github.com/FlexMeasures/flexmeasures/pull/1613>`_]
* Improved authorization checks for modifying roles [see `PR #1517 <https://github.com/FlexMeasures/flexmeasures/pull/1517>`_]
* In authorization, prevent accidental errors by not matching empty principals [see `PR #1556 <https://github.com/FlexMeasures/flexmeasures/pull/1556>`_]
* Tests: guarantee a clean db upon creating the test db [see `PR #1518 <https://github.com/FlexMeasures/flexmeasures/pull/1518>`_]
* Stopped testing Python3.8 in our GitHub Actions CI [see `PR #1541 <https://github.com/FlexMeasures/flexmeasures/pull/1541>`_]
* Stopped auto-deploying to Seita's staging server on commits to main. Kept scripts and documentation how to do it. Added short description of the two existing CI workflows [see `PR #1552 <https://github.com/FlexMeasures/flexmeasures/pull/1552>`_]
* Explain white-labeling in documentation [see `PR #1587 <https://github.com/FlexMeasures/flexmeasures/pull/1587>`_]
* Changed example ``docker-compose.yaml`` to persist database on local volume [see `PR #1584 <https://github.com/FlexMeasures/flexmeasures/pull/1584>`_]

Bugfixes
-----------
* Prevent redundant second call to fetch chart data on page load and start replay button [see `PR #1586 <https://github.com/FlexMeasures/flexmeasures/pull/1586>`_ and `PR #1596 <https://github.com/FlexMeasures/flexmeasures/pull/1596>`_]
* On the asset context page, send the highest ancestor as site_asset (then the asset context view uses this to look up sensors for the flex-context) [see `PR #1581 <https://www.github.com/FlexMeasures/flexmeasures/pull/1581>`_]
* Fix support for using 3-digit hex colors in account color scheme [see `PR #1569 <https://github.com/FlexMeasures/flexmeasures/pull/1569>`_]
* Fix deletion of sensors in the UI, also move the delete button for assets & sensors to the bottom of the page [see `PR #1597 <https://github.com/FlexMeasures/flexmeasures/pull/1597>`_]


v0.26.1 | June 9, 2025
============================

Bugfixes
-----------
* Fixed backwards compatibility for users still using deprecated flex-context fields [see `PR #1528 <https://github.com/FlexMeasures/flexmeasures/pull/1528>`_]
* Show job information again on the job page on rq-dashboard [see `PR #1526 <https://github.com/FlexMeasures/flexmeasures/pull/1526>`_]


v0.26.0 | June 3, 2025
============================

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/v026-relaxed-scheduling-cleaner-asset-pages/>`_.

.. warning:: Upgrading to this version requires running ``flexmeasures db upgrade`` (you can create a backup first with ``flexmeasures db-ops dump``).

New features
-------------
* Support saving the scheduled :abbr:`SoC (state of charge)` by referencing an appropriate sensor in the ``flex-model`` field ``state-of-charge`` [see `PR #1392 <https://github.com/FlexMeasures/flexmeasures/pull/1392>`_ and `PR #1406 <https://github.com/FlexMeasures/flexmeasures/pull/1406>`_]
* Allow relaxing :abbr:`SoC (state of charge)` minima and maxima, by setting penalties for not meeting these constraints, using two new ``flex-context`` fields [see `PR #1300 <https://github.com/FlexMeasures/flexmeasures/pull/1300>`_]
* Allow relaxing device-level power constraints, by setting penalties for not meeting these constraints, using two new ``flex-context`` fields [see `PR #1405 <https://github.com/FlexMeasures/flexmeasures/pull/1405>`_]
* Add flex-context fields to toggle on/off relaxation of various constraints [see `PR #1511 <https://github.com/FlexMeasures/flexmeasures/pull/1511>`_]
* Add sensor attribute (``frequency``) to align incoming measurements to a specified time interval [see `PR #1461 <https://github.com/FlexMeasures/flexmeasures/pull/1461>`_]
* Save changes in asset flex-context form right away [see `PR #1390 <https://github.com/FlexMeasures/flexmeasures/pull/1390>`_]
* Extending sensor CRUD functionality to the UI [see `PR #1394 <https://github.com/FlexMeasures/flexmeasures/pull/1394>`_ and `PR #1413 <https://github.com/FlexMeasures/flexmeasures/pull/1413>`_]
* Marker clusters on the dashboard map expand in a tree to show the hierarchical relationship of the assets they represent [see `PR #1410 <https://github.com/FlexMeasures/flexmeasures/pull/1410>`_]
* Load the sensors individually on the Sensors status page. Reload the jobs table using Ajax calls. Improve page performance and avoid timeouts [see `PR #1425 <https://github.com/FlexMeasures/flexmeasures/pull/1425>`_ and `PR #1466 <https://github.com/FlexMeasures/flexmeasures/pull/1466>`_]
* New pages for `Properties`, `Graphs`, `Context`, `Status` and `Audit Log`. Simplified the main asset page [see `PR #1416 <https://github.com/FlexMeasures/flexmeasures/pull/1416>`_, `PR #1387 <https://github.com/FlexMeasures/flexmeasures/pull/1387>`_, `PR #1442 <https://github.com/FlexMeasures/flexmeasures/pull/1442>`_, `PR #1470 <https://github.com/FlexMeasures/flexmeasures/pull/1470>`_, `PR #1473 <https://github.com/FlexMeasures/flexmeasures/pull/1473>`_, `PR #1478 <https://github.com/FlexMeasures/flexmeasures/pull/1478>`_, `PR #1480 <https://github.com/FlexMeasures/flexmeasures/pull/1480>`_ and `PR #1482 <https://github.com/FlexMeasures/flexmeasures/pull/1482>`_]
* Only show important sensors statuses (flex-context and graph sensors) on the status page [see `PR #1439 <https://github.com/FlexMeasures/flexmeasures/pull/1439>`_]
* Let the user interact with the breadcrumbs on asset graphs page when the graphs are loading [see `PR #1472 <https://github.com/FlexMeasures/flexmeasures/pull/1472>`_]
* Added DB migrations to apply server defaults to ``generic_asset`` and ``data_sources`` tables [see `PR #1488 <https://github.com/FlexMeasures/flexmeasures/pull/1488>`_]
* Show visually distinct siblings and children in the assets dropdown [see `PR #1504 <https://github.com/FlexMeasures/flexmeasures/pull/1504>`_]
* Add resolution back to the CLI belief plotting [see `PR #1500 <https://github.com/FlexMeasures/flexmeasures/pull/1500>`_]
* Improved permission validation for user role updates [see `PR #1465 <https://github.com/FlexMeasures/flexmeasures/pull/1465>`_]
* Statistics shown in the UI default to that of the freshest source [see `PR #1399 <https://github.com/FlexMeasures/flexmeasures/pull/1399/>`_]

Infrastructure / Support
------------------------
* Move to using a ``pyproject.toml`` [see `PR #1419 <https://www.github.com/FlexMeasures/flexmeasures/pull/1419>`_]
* Upgraded dependencies [see `PR #1400 <https://www.github.com/FlexMeasures/flexmeasures/pull/1400>`_, `PR #1444 <https://www.github.com/FlexMeasures/flexmeasures/pull/1444>`_, `PR #1448 <https://www.github.com/FlexMeasures/flexmeasures/pull/1448>`_, `PR #1484 <https://www.github.com/FlexMeasures/flexmeasures/pull/1484>`_, `PR #1490 <https://www.github.com/FlexMeasures/flexmeasures/pull/1490>`_ and `PR #1497 <https://www.github.com/FlexMeasures/flexmeasures/pull/1497>`_]
* Save last N jobs from any queue and registry to a file, and support filtering by asset ID or sensor ID [see `PR #1411 <https://github.com/FlexMeasures/flexmeasures/pull/1411>`_]
* Prevent accidentally still logging a warning in case a reporter already stopped using the ``use_latest_version_only`` argument [see `PR #1510 <https://github.com/FlexMeasures/flexmeasures/pull/1510>`_]
* Describe four supported user roles explicitly (docs and code) [see `PR #1451 <https://github.com/FlexMeasures/flexmeasures/pull/1451>`_]
* Updated the directory structure for crud operations for assets, sensors, users and accounts [see `PR #1467 <https://github.com/FlexMeasures/flexmeasures/pull/1467>`_ and `PR #1471 <https://github.com/FlexMeasures/flexmeasures/pull/1471>`_]
* Docs: Add tutorial scripts [see `PR #1505 <https://github.com/FlexMeasures/flexmeasures/pull/1505>`_]
* Docs: fix graphs page for assets in toy tutorial, display plotted sensors when CLI shows asset info [see `PR #1501 <https://github.com/FlexMeasures/flexmeasures/pull/1501>`_]

Bugfixes
-----------
* Fixed two alternatives for expressing a variable quantity as a time series; specifically, those involving the ``duration`` field [see `PR #1433 <https://github.com/FlexMeasures/flexmeasures/pull/1433>`_]
* Fix the preference to delay curtailment of any device [see `PR #1498 <https://github.com/FlexMeasures/flexmeasures/pull/1498>`_ and `PR #1499 <https://github.com/FlexMeasures/flexmeasures/pull/1499>`_]
* The data dashboard now supports overlapping sensors with instantaneous and non-instantaneous resolutions [see `PR #1407 <https://github.com/FlexMeasures/flexmeasures/pull/1407>`_]
* Fix map not loading when editing an asset [see `PR #1414 <https://github.com/FlexMeasures/flexmeasures/pull/1414>`_]
* Fix ``flexmeasures add schedule for-storage`` after flex-context database migration [see `PR #1417 <https://github.com/FlexMeasures/flexmeasures/pull/1417>`_ and `PR #1449 <https://github.com/FlexMeasures/flexmeasures/pull/1449>`_]
* Fix overriding of flex-context when asset is edited on the UI [see `PR #1469 <https://github.com/FlexMeasures/flexmeasures/pull/1469>`_]
* Support entering audit log entries by detached user instances [see `PR #1483 <https://github.com/FlexMeasures/flexmeasures/pull/1483>`_]
* Make flex context usage safer against this field being `None` [see `PR #1503 <https://github.com/FlexMeasures/flexmeasures/pull/1503>`_]


v0.25.0 | April 1, 2025
============================

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/v025-flex-context-fully-editable-nicer-status-page/>`_.

.. warning:: Upgrading to this version requires running ``flexmeasures db upgrade`` (you can create a backup first with ``flexmeasures db-ops dump``).

New features
-------------
* Added a UI editor (form modal) to edit an asset's flex-context [see `PR #1320 <https://github.com/FlexMeasures/flexmeasures/pull/1320>`_, `PR #1365 <https://github.com/FlexMeasures/flexmeasures/pull/1365>`_ and `PR #1364 <https://github.com/FlexMeasures/flexmeasures/pull/1364>`_]
* Improve asset status page - distinguish better by data source type [see `PR #1022 <https://github.com/FlexMeasures/flexmeasures/pull/1022/>`_]
* Better y-axis titles for charts that show multiple sensors with a shared unit [see `PR #1346 <https://github.com/FlexMeasures/flexmeasures/pull/1346>`_]
* Add CLI command ``flexmeasures jobs save-last-failed`` (since v0.26: ``flexmeasures jobs save-last``) for saving the last failed jobs [see `PR #1342 <https://www.github.com/FlexMeasures/flexmeasures/pull/1342>`_ and `PR #1359 <https://github.com/FlexMeasures/flexmeasures/pull/1359>`_]
* Add CLI command ``flexmeasures jobs delete-queue`` for deleting an obsolete queue [see `PR #1351 <https://www.github.com/FlexMeasures/flexmeasures/pull/1351>`_]

Infrastructure / Support
------------------------
* Support multi-asset scheduling in the ``StorageScheduler`` and job queueing - functionality for (plugin) developers (incl. prep work for future API endpoint for multi-asset scheduling) [see `PR #1313 <https://github.com/FlexMeasures/flexmeasures/pull/1313>`_]
* Support PV curtailment in the ``StorageScheduler`` [see `PR #1395 <https://github.com/FlexMeasures/flexmeasures/pull/1395>`_]
* Validate shared units are used in time series segments of flex-context prices [see `PR #1396 <https://github.com/FlexMeasures/flexmeasures/pull/1396>`_]
* Migrate data for the ``flex-context`` of an asset to a dedicated column in the database table for assets [see `PR #1293 <https://github.com/FlexMeasures/flexmeasures/pull/1293>`_, `PR #1354 <https://github.com/FlexMeasures/flexmeasures/pull/1354>`_ and `PR #1380 <https://github.com/FlexMeasures/flexmeasures/pull/1380>`_]
* Enhance reporting infrastructure by ensuring that all ``Sensor.search_beliefs`` filters can be used as report parameters [see `PR #1318 <https://github.com/FlexMeasures/flexmeasures/pull/1318>`_]
* Improve searching for multi-sourced data by returning data from only the latest version of a data generator (e.g. forecaster or scheduler) by default, when using ``Sensor.search_beliefs`` [see `PR #1306 <https://github.com/FlexMeasures/flexmeasures/pull/1306>`_]
* Extra reporter tests [see `PR #1317 <https://github.com/FlexMeasures/flexmeasures/pull/1317>`_]
* Catch invalid time windows passed to ``flexmeasures add report`` [see `PR #1324 <https://github.com/FlexMeasures/flexmeasures/pull/1324>`_]
* Test utility function for device scheduling in a multi-asset setting (sequential and simultaneous) [see `PR #1341 <https://github.com/FlexMeasures/flexmeasures/pull/1341>`_]
* Add utils doctests to our CI pipeline [see `PR #1347 <https://github.com/FlexMeasures/flexmeasures/pull/1347>`_]
* Clarify default limitations to concurrent connections [see `PR #1391 <https://github.com/FlexMeasures/flexmeasures/pull/1391>`_]


v0.24.1 | February 27, 2025
============================

Infrastructure / Support
------------------------
* Update cache and Ubuntu versions used for testing in GitHub Actions [see `PR #1329 <https://github.com/FlexMeasures/flexmeasures/pull/1329>`_]

Bugfixes
-----------
* Fix map not loading when editing an asset [see `PR #1310 <https://github.com/FlexMeasures/flexmeasures/pull/1310>`_]
* Add missing support for fallback attribute for the ``soc-usage`` and ``soc-gain`` fields of the ``flex-model`` [see `PR #1340 <https://github.com/FlexMeasures/flexmeasures/pull/1340>`_]


v0.24.0 | January 7, 2025
============================

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/024-more-expressive-congestion-modeling-data-dashboards/>`_.

.. warning:: Upgrading to this version requires running ``flexmeasures db upgrade`` (you can create a backup first with ``flexmeasures db-ops dump``).

New features
-------------
* Allow scheduling against energy contracts, capacity contracts and peak contracts simultaneously, using various new ``flex-context`` fields [see `PR #1144 <https://github.com/FlexMeasures/flexmeasures/pull/1144>`_]
* Allow using numeric values for ``flex-model`` fields accepting dimensionless quantities [see `PR #1299 <https://github.com/FlexMeasures/flexmeasures/pull/1299>`_]
* The data chart on the asset page splits up its color-coded sensor legend when showing more than 7 sensors, becoming a legend per subplot [see `PR #1176 <https://github.com/FlexMeasures/flexmeasures/pull/1176>`_ and `PR #1193 <https://github.com/FlexMeasures/flexmeasures/pull/1193>`_]
* Speed up loading the users page, by making the pagination backend-based and adding support for that in the API [see `PR #1160 <https://github.com/FlexMeasures/flexmeasures/pull/1160>`_]
* X-axis labels in CLI plots show datetime values in a readable and informative format [see `PR #1172 <https://github.com/FlexMeasures/flexmeasures/pull/1172>`_]
* Enhanced API for listing sensors: Added filtering and pagination on sensor index endpoint and created new endpoint to get all sensors under an asset [see `PR #1191 <https://github.com/FlexMeasures/flexmeasures/pull/1191>`_ and `PR #1219 <https://github.com/FlexMeasures/flexmeasures/pull/1219>`_]
* Speed up loading the accounts page by making the pagination backend-based and adding support for that in the API [see `PR #1196 <https://github.com/FlexMeasures/flexmeasures/pull/1196>`_]
* Speed up loading the account detail page by by switching to server-side pagination for assets, replacing client-side pagination [see `PR #1202 <https://github.com/FlexMeasures/flexmeasures/pull/1202>`_]
* Added form to edit an asset's sensors_to_show data directly from the UI [see `PR #1212 <https://github.com/FlexMeasures/flexmeasures/pull/1212>`_]
* Speed up loading on audit log tables page by switching to server-side pagination, replacing client-side pagination [see `PR #1274 <https://github.com/FlexMeasures/flexmeasures/pull/1274>`_ and `PR #1272 <https://github.com/FlexMeasures/flexmeasures/pull/1272>`_]
* Simplify and globalize UI messages, using Toast [see `PR #1207 <https://github.com/FlexMeasures/flexmeasures/pull/1207>`_]
* Power sensors created through the CLI no longer require a capacity attribute to be set [see `PR #1234 <https://github.com/FlexMeasures/flexmeasures/pull/1234>`_]

Infrastructure / Support
------------------------
* The breadcrumbs on asset and sensor pages can now be customized [see `PR #1257 <https://github.com/FlexMeasures/flexmeasures/pull/1257>`_]
* The monitoring command to check for users who have been absent too long now can be used to keep data volume low and be more effective [see `PR #1268 <https://github.com/FlexMeasures/flexmeasures/pull/1268>`_]
* Speed up status page by choosing for a faster query (only latest belief needed) [see `PR #1142 <https://github.com/FlexMeasures/flexmeasures/pull/1142>`_]
* Speed up user page (for users with many assets) [see `PR #1286 <https://github.com/FlexMeasures/flexmeasures/pull/1286>`_]
* For MacOS developers, install HiGHS solver automatically [see `PR #1187 <https://github.com/FlexMeasures/flexmeasures/pull/1187>`_]
* Migrate data for the ``sensors_to_show`` asset attribute to a dedicated column in the database table for assets [see `PR #1200 <https://github.com/FlexMeasures/flexmeasures/pull/1200>`_ and `PR #1282 <https://github.com/FlexMeasures/flexmeasures/pull/1282>`_]
* Add support for installing FlexMeasures under Python 3.12 [see `PR #1233 <https://github.com/FlexMeasures/flexmeasures/pull/1233>`_]
* Better error handling in UI, for example, in case of a forgotten ``flexmeasures db upgrade`` [see `PR #1302 <https://github.com/FlexMeasures/flexmeasures/pull/1302>`_]

Bugfixes
-----------
* Fix table sorting on the assets, accounts and users page (regression from `PR #988 <https://github.com/FlexMeasures/flexmeasures/pull/988>`_) [see `PR #1239 <https://github.com/FlexMeasures/flexmeasures/pull/1239>`_, `PR #1242 <https://github.com/FlexMeasures/flexmeasures/pull/1242>`_, `PR #1248 <https://github.com/FlexMeasures/flexmeasures/pull/1248>`_, `PR #1247 <https://github.com/FlexMeasures/flexmeasures/pull/1247>`_ and `PR #1272 <https://github.com/FlexMeasures/flexmeasures/pull/1272>`_]
* Fix ``flexmeasures delete measurements`` and ``flexmeasures delete prognoses`` which had an error in counting affected rows after SQLAlchemy2.0 upgrade [see `PR #1095 <https://github.com/FlexMeasures/flexmeasures/pull/1095>`_ and `PR #1303 <https://github.com/FlexMeasures/flexmeasures/pull/1303>`_]
* Fix asset count on the user page, which showed 0 assets after (de)activating a user or resetting their password [see `PR #1251 <https://github.com/FlexMeasures/flexmeasures/pull/1251>`_]
* The UI footer now stays at the bottom even on pages with little content [see `PR #1204 <https://github.com/FlexMeasures/flexmeasures/pull/1204>`_]
* Correct stroke dash (based on source type) for forecasts made by forecasters included in FlexMeasures [see `PR #1211 <https://www.github.com/FlexMeasures/flexmeasures/pull/1211>`_]
* Show the correct :abbr:`UTC (Coordinated Universal Time)` offset for the data's time span as shown under sensor stats in the UI [see `PR #1213 <https://github.com/FlexMeasures/flexmeasures/pull/1213>`_]
* Fixed issue where audit log buttons are visible to users without the necessary permissions [see `PR #1228 <https://github.com/FlexMeasures/flexmeasures/pull/1228>`_]
* Fix issue with displaying ``deactivate user`` and ``reset password`` buttons for non admin users [see `PR #1220 <https://github.com/FlexMeasures/flexmeasures/pull/1220>`_]
* Resolve overlapping time series segments in several flex-model and flex-context fields in a way befitting their nature [see `PR #1223 <https://github.com/FlexMeasures/flexmeasures/pull/1223>`_]


v0.23.2 | December 16, 2024
============================

Bugfixes
-----------
* Correct source filters on reporter input, and support piping additional transformations in the ``PandasReporter`` [see `PR #1284 <https://github.com/FlexMeasures/flexmeasures/pull/1284>`_]


v0.23.1 | November 12, 2024
============================

Bugfixes
-----------
* Correct unit conversion of reporter output to output sensor [see `PR #1238 <https://github.com/FlexMeasures/flexmeasures/pull/1238>`_]


v0.23.0 | September 18, 2024
============================

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/023-data-insights-and-white-labelling/>`_.

.. warning:: Upgrading to this version requires running ``flexmeasures db upgrade`` (you can create a backup first with ``flexmeasures db-ops dump``).

New features
-------------
* New chart type on sensor page: histogram [see `PR #1143 <https://github.com/FlexMeasures/flexmeasures/pull/1143>`_]
* Add basic sensor info to sensor page [see `PR #1115 <https://github.com/FlexMeasures/flexmeasures/pull/1115>`_]
* Add `Statistics` table on the sensor page and also add `api/v3_0/sensors/<id>/stats` endpoint to get sensor statistics [see `PR #1116 <https://github.com/FlexMeasures/flexmeasures/pull/1116>`_]
* Support adding custom titles to the graphs on the asset page, by extending the ``sensors_to_show`` format [see `PR #1125 <https://github.com/FlexMeasures/flexmeasures/pull/1125>`_ and `PR #1177 <https://github.com/FlexMeasures/flexmeasures/pull/1177>`_]
* Support zoom-in action on the asset and sensor charts [see `PR #1130 <https://github.com/FlexMeasures/flexmeasures/pull/1130>`_]
* Speed up loading the assets page, by making the pagination backend-based and adding support for that in the API, and by enabling to query all accounts one can see in a single call (for admins and consultants) [see `PR #988 <https://github.com/FlexMeasures/flexmeasures/pull/988>`_]
* Added Primary and Secondary colors to account for white-labelled UI themes [see `PR #1137 <https://github.com/FlexMeasures/flexmeasures/pull/1137>`_]
* Added Logo URL to account for white-labelled UI themes [see `PR #1145 <https://github.com/FlexMeasures/flexmeasures/pull/1145>`_]
* Added PopUp form to edit account details [see `PR #1152 <https://github.com/FlexMeasures/flexmeasures/pull/1152>`_]
* When listing past jobs on the `Tasks` page, show the most recent jobs first [see `PR #1163 <https://github.com/FlexMeasures/flexmeasures/pull/1163>`_]
* Introduce the ``VariableQuantityField`` to allow three ways of passing a variable quantity in most of the ``flex-model`` and ``flex-context`` fields [see `PR #1127 <https://github.com/FlexMeasures/flexmeasures/pull/1127>`_ and `PR #1138 <https://github.com/FlexMeasures/flexmeasures/pull/1138>`_]
* Support directly passing a fixed price in the ``flex-context`` using the new fields ``consumption-price`` and ``production-price``, which are meant to replace the ``consumption-price-sensor`` and ``production-price-sensor`` fields, respectively [see `PR #1028 <https://github.com/FlexMeasures/flexmeasures/pull/1028>`_]

Infrastructure / Support
------------------------
* Save beliefs faster by bulk saving [see `PR #1159 <https://github.com/FlexMeasures/flexmeasures/pull/1159>`_]
* Support new single-belief fast track (looking up only one belief) [see `PR #1067 <https://github.com/FlexMeasures/flexmeasures/pull/1067>`_]
* Add new annotation types: ``"error"`` and ``"warning"`` [see `PR #1131 <https://github.com/FlexMeasures/flexmeasures/pull/1131>`_ and `PR #1150 <https://github.com/FlexMeasures/flexmeasures/pull/1150>`_]
* When deleting a sensor, asset or account, delete any annotations that belong to them [see `PR #1151 <https://github.com/FlexMeasures/flexmeasures/pull/1151>`_]
* Removed deprecated ``app.schedulers`` and ``app.forecasters`` (use ``app.data_generators["scheduler"]`` and ``app.data_generators["forecaster"]`` instead) [see `PR #1098 <https://github.com/FlexMeasures/flexmeasures/pull/1098/>`_]
* Introduced dynamic, JavaScript-generated toast notifications [see `PR #1152 <https://github.com/FlexMeasures/flexmeasures/pull/1152>`_]

Bugfixes
-----------
* Fix string length exceeding the 255-character limit in the `event` field of `AssetAuditLog` by truncating long updates and logging each field or attribute change individually [see `PR #1162 <https://github.com/FlexMeasures/flexmeasures/pull/1162>`_]
* Fix image carousel on the login page [see `PR #1154 <https://github.com/FlexMeasures/flexmeasures/pull/1154>`_]
* Fix styling for User and Documentation menu items [see `PR #1140 <https://github.com/FlexMeasures/flexmeasures/pull/1140>`_]
* Fix styling of sensor page, especially the graph chart dropdown [see `PR #1148 <https://github.com/FlexMeasures/flexmeasures/pull/1148>`_]
* Fix posting a single instantaneous belief [see `PR #1129 <https://github.com/FlexMeasures/flexmeasures/pull/1129>`_]
* Allow reassigning a public asset to private ownership using the ``flexmeasures edit transfer-ownership`` CLI command [see `PR #1123 <https://github.com/FlexMeasures/flexmeasures/pull/1123>`_]
* Fix missing value on spring :abbr:`DST (Daylight Saving Time)` transition for ``PandasReporter`` using daily sensor as input [see `PR #1122 <https://github.com/FlexMeasures/flexmeasures/pull/1122>`_]
* Fix date range persistence on session across different pages [see `PR #1165 <https://github.com/FlexMeasures/flexmeasures/pull/1165>`_]
* Fix issue with account creation failing when the ``--logo-url`` option is omitted [see related PRs `PR #1167 <https://github.com/FlexMeasures/flexmeasures/pull/1167>`_ and `PR #1145 <https://github.com/FlexMeasures/flexmeasures/pull/1145>`_]
* Fix ordering of audit logs (asset, account) and job list on status page [see `PR #1179 <https://github.com/FlexMeasures/flexmeasures/pull/1179>_` and `PR #1183 <https://github.com/FlexMeasures/flexmeasures/pull/1183>`_]


v0.22.0 | June 29, 2024
============================

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/022-editing-flex-context/>`_.

New features
-------------
* Add `/asset/<id>/auditlog` to view asset related actions [see `PR #1067 <https://github.com/FlexMeasures/flexmeasures/pull/1067>`_]
* On the `/sensor/id` page, allow to link to it with a date range and to copy current view as URL [see `PR #1094 <https://github.com/FlexMeasures/flexmeasures/pull/1094>`_]
* Flex-context (price sensors and inflexible device sensors) can now be set on the asset page (and are part of GenericAsset model) [see `PR #1059 <https://github.com/FlexMeasures/flexmeasures/pull/1059/>`_]
* On the asset page's default view, facilitate comparison by showing the two default sensors together if they record the same unit [see `PR #1066 <https://github.com/FlexMeasures/flexmeasures/pull/1066>`_]
* Add flex-context sensors to status page [see `PR #1102 <https://github.com/FlexMeasures/flexmeasures/pull/1102>`_]
* Show tooltips on (mobile) touch screen [see `PR #1062 <https://github.com/FlexMeasures/flexmeasures/pull/1062>`_]

Infrastructure / Support
------------------------
* Add MailHog to docker-compose stack for testing email functionality [see `PR #1112 <https://github.com/FlexMeasures/flexmeasures/pull/1112>`_]
* Allow installing dependencies in docker-compose worker [see `PR #1057 <https://github.com/FlexMeasures/flexmeasures/pull/1057/>`_]
* Add unit conversion to the input and output data of the ``PandasReporter`` [see `PR #1044 <https://github.com/FlexMeasures/flexmeasures/pull/1044/>`_]
* Add option ``droplevels`` to the ``PandasReporter`` to drop all the levels except the ``event_start`` and ``event_value`` [see `PR #1043 <https://github.com/FlexMeasures/flexmeasures/pull/1043/>`_]
* ``PandasReporter`` accepts the parameter ``use_latest_version_only`` to filter input data [see `PR #1045 <https://github.com/FlexMeasures/flexmeasures/pull/1045/>`_]
* ``flexmeasures show beliefs`` uses the entity path (`<Account>/../<Sensor>`) in case of duplicated sensors [see `PR #1026 <https://github.com/FlexMeasures/flexmeasures/pull/1026/>`_]
* Add ``--resolution`` option to ``flexmeasures show chart`` to produce charts in different time resolutions [see `PR #1007 <https://github.com/FlexMeasures/flexmeasures/pull/1007/>`_]
* Add ``FLEXMEASURES_JSON_COMPACT`` config setting and deprecate ``JSONIFY_PRETTYPRINT_REGULAR`` setting [see `PR #1090 <https://github.com/FlexMeasures/flexmeasures/pull/1090/>`_]

Bugfixes
-----------
* Fix ordering of jobs on the asset status page [see `PR #1106 <https://github.com/FlexMeasures/flexmeasures/pull/1106>`_]
* Relax max staleness for status page using 2 * event_resolution as default instead of immediate staleness [see `PR #1108 <https://github.com/FlexMeasures/flexmeasures/pull/1108>`_]


v0.21.0 | May 16, 2024
============================

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/021-service-better-status-and-audit/>`_.

.. warning:: Upgrading to this version requires running ``flexmeasures db upgrade`` (you can create a backup first with ``flexmeasures db-ops dump``).

New features
-------------
* Add `/asset/<id>/status` page to view asset statuses [see `PR #941 <https://github.com/FlexMeasures/flexmeasures/pull/941>`_ and `PR #1035 <https://github.com/FlexMeasures/flexmeasures/pull/1035>`_]
* Add `/account/<id>/auditlog` and `/user/<id>/auditlog` to view user and account related actions [see `PR #1042 <https://github.com/FlexMeasures/flexmeasures/pull/1042>`_]
* Support ``start_date`` and ``end_date`` query parameters for the asset page [see `PR #1030 <https://github.com/FlexMeasures/flexmeasures/pull/1030>`_]
* In plots, add the asset name to the title of the tooltip to improve the identification of the lines [see `PR #1054 <https://github.com/FlexMeasures/flexmeasures/pull/1054>`_]
* On asset page, show sensor IDs in sensor table [see `PR #1053 <https://github.com/FlexMeasures/flexmeasures/pull/1053>`_]

Bugfixes
-----------
* Prevent the time window in the UI from moving to the latest data when refreshing the asset page [see `PR #1046 <https://github.com/FlexMeasures/flexmeasures/pull/1046>`_ and `PR #1056 <https://github.com/FlexMeasures/flexmeasures/pull/1056>`_]

Infrastructure / Support
------------------------
* Include started, deferred and scheduled jobs in the overview printed by the CLI command ``flexmeasures jobs show-queues`` [see `PR #1036 <https://github.com/FlexMeasures/flexmeasures/pull/1036>`_]
* Make it as convenient to clear deferred or scheduled jobs from a queue as it was to clear failed jobs from a queue [see `PR #1037 <https://github.com/FlexMeasures/flexmeasures/pull/1037>`_]


v0.20.1 | May 7, 2024
============================

Bugfixes
-----------
* Prevent **p**\ lay/**p**\ ause/**s**\ top of replays when editing a text field in the UI [see `PR #1024 <https://github.com/FlexMeasures/flexmeasures/pull/1024>`_]
* Skip unit conversion of :abbr:`SoC (state of charge)` related fields that are defined as sensors in a ``flex-model`` (specifically, ``soc-maxima``, ``soc-minima`` and ``soc-targets`` [see `PR #1047 <https://github.com/FlexMeasures/flexmeasures/pull/1047>`_]


v0.20.0 | March 26, 2024
============================

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/020-faster-data-reads/>`__.

.. warning:: From this version on, the config setting ``FLEXMEASURES_FORCE_HTTPS`` decides whether to enforce HTTPS on requests - and it defaults to ``False``. Previously, this was governed by ``FLASK_ENV`` or ``FLEXMEASURES_ENV`` being set to something else than ``"documentation"`` or ``"development"``. This new way is more clear, but you might be in need of using this setting before upgrading.

New features
-------------
* Add command ``flexmeasures edit transfer-ownership`` to transfer the ownership of an asset and its children from one account to another [see `PR #983 <https://github.com/FlexMeasures/flexmeasures/pull/983>`_]
* Support defining the ``site-power-capacity``, ``site-consumption-capacity`` and ``site-production-capacity`` as a sensor in the API and CLI [see `PR #985 <https://github.com/FlexMeasures/flexmeasures/pull/985>`_]
* Support defining the ``soc-minima``, ``soc-maxima`` and ``soc-targets`` as sensors in the API [see `PR #996 <https://github.com/FlexMeasures/flexmeasures/pull/996>`_]
* Support defining inflexible power sensors with arbitrary power and energy units [see `PR #1007 <https://github.com/FlexMeasures/flexmeasures/pull/1007>`_]
* Support saving beliefs with a ``belief_horizon`` in the ``PandasReporter`` [see `PR #1013 <https://github.com/FlexMeasures/flexmeasures/pull/1013>`_]
* Skip the check of the output event resolution in any ``Reporter`` with the field ``check_output_resolution`` [see `PR #1009 <https://github.com/FlexMeasures/flexmeasures/pull/1009>`_]

Bugfixes
-----------
* Use minimum event resolution of the input (instead of the output) sensors for the belief search parameters [see `PR #1010 <https://github.com/FlexMeasures/flexmeasures/pull/1010>`_]

Infrastructure / Support
------------------------
* Align map layers with custom asset types in the UI's dashboard, also facilitating capturing asset types defined within FlexMeasures plugins [see `PR #1017 <https://github.com/FlexMeasures/flexmeasures/pull/1017>`_]
* Improve processing time for deleting beliefs via CLI [see `PR #1005 <https://github.com/FlexMeasures/flexmeasures/pull/1005>`_]
* Support deleting beliefs via CLI for all offspring assets at once [see `PR #1003 <https://github.com/FlexMeasures/flexmeasures/pull/1003>`_]
* Add setting ``FLEXMEASURES_FORCE_HTTPS`` to explicitly toggle if HTTPS should be used for all requests [see `PR #1008 <https://github.com/FlexMeasures/flexmeasures/pull/1008>`_]
* Make flexmeasures installable locally on macOS [see `PR #1000 <https://github.com/FlexMeasures/flexmeasures/pull/1000>`_]
* Align API endpoint policy w.r.t. trailing slash [see `PR #1014 <https://github.com/FlexMeasures/flexmeasures/pull/1014>`_]


v0.19.2 | March 1, 2024
============================

.. note:: Optionally, run ``flexmeasures db upgrade`` after upgrading to this version for enhanced database performance on time series queries.

* Upgrade timely-beliefs to enhance our main time series query and fix a database index on time series data, leading to significantly better performance [see `PR #992 <https://github.com/FlexMeasures/flexmeasures/pull/992>`_]
* Fix server error on loading the asset page for a public asset, due to a bug in the breadcrumb's sibling navigation [see `PR #991 <https://github.com/FlexMeasures/flexmeasures/pull/991>`_]
* Restore compatibility with the `flexmeasures-openweathermap plugin <https://github.com/SeitaBV/flexmeasures-openweathermap>`_ by fixing the query for the closest weather sensor to a given asset [see `PR #997 <https://github.com/FlexMeasures/flexmeasures/pull/997>`_]


v0.19.1 | February 26, 2024
============================

* Support defining the ``power-capacity`` as a sensor in the API and CLI [see `PR #987 <https://github.com/FlexMeasures/flexmeasures/pull/987>`_]


v0.19.0 | February 18, 2024
============================

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/019-asset-nesting/>`__.

.. warning:: This version replaces ``FLASK_ENV`` with ``FLEXMEASURES_ENV`` (``FLASK_ENV`` will still be used as a fallback).

New features
-------------
* List child assets on the asset page [see `PR #967 <https://github.com/FlexMeasures/flexmeasures/pull/967>`_]
* Expand the UI's breadcrumb functionality with the ability to navigate directly to sibling assets and sensors using their child-parent relationship [see `PR #977 <https://github.com/FlexMeasures/flexmeasures/pull/977>`_]
* Enable the use of QuantityOrSensor fields for the ``flexmeasures add schedule for-storage`` CLI command [see `PR #966 <https://github.com/FlexMeasures/flexmeasures/pull/966>`_]
* CLI support for showing/savings time series data for a given type of source only, with the new ``--source-type`` option of ``flexmeasures show beliefs``, which let's you filter out schedules, forecasts, or data POSTed by users (through the API), which each have a different source type [see `PR #976 <https://github.com/FlexMeasures/flexmeasures/pull/976>`_]
* New CLI command ``flexmeasures delete beliefs`` to delete all beliefs on a given sensor (or multiple sensors) or on sensors of a given asset (or multiple assets) [see `PR #975 <https://github.com/FlexMeasures/flexmeasures/pull/975>`_]
* Support for defining the storage efficiency as a sensor or quantity for the ``StorageScheduler`` [see `PR #965 <https://github.com/FlexMeasures/flexmeasures/pull/965>`_]
* Support a less verbose way of setting the same :abbr:`SoC (state of charge)` constraint for a given time window [see `PR #899 <https://github.com/FlexMeasures/flexmeasures/pull/899>`_]

Infrastructure / Support
------------------------
* Deprecate use of flask's ``FLASK_ENV`` variable and replace it with ``FLEXMEASURES_ENV`` [see `PR #907 <https://github.com/FlexMeasures/flexmeasures/pull/907>`_]
* Streamline CLI option naming by favoring ``--<entity>`` over ``--<entity>-id`` [see `PR #946 <https://github.com/FlexMeasures/flexmeasures/pull/946>`_]
* Documentation: improve index page, installation overview, feature overview incl. flex-model overview and UI screenshots [see `PR #953 <https://github.com/FlexMeasures/flexmeasures/pull/953>`_]
* Faster database queries of time series data by upgrading SQLAlchemy and timely-beliefs [see `PR #938 <https://github.com/FlexMeasures/flexmeasures/pull/938>`_]



v0.18.2 | February 26, 2024
============================

* Convert unit of the power capacities to ``MW`` instead of that of the storage power sensor [see `PR #979 <https://github.com/FlexMeasures/flexmeasures/pull/979>`_]
* Automatically update table navigation in the UI without requiring users to hard refresh their browser [see `PR #961 <https://github.com/FlexMeasures/flexmeasures/pull/961>`_]
* Updated documentation to enhance clarity for integrating plugins within the FlexMeasures Docker container [see `PR #958 <https://github.com/FlexMeasures/flexmeasures/pull/958>`_]
* Support defining the ``power-capacity`` as a sensor in the API [see `PR #987 <https://github.com/FlexMeasures/flexmeasures/pull/987>`_]


v0.18.1 | January 15, 2024
============================

.. warning:: Upgrading to this version requires running ``flexmeasures db upgrade`` (you can create a backup first with ``flexmeasures db-ops dump``).

Bugfixes
-----------
* Fix database migrations meant to clean up deprecated tables [see `PR #960 <https://github.com/FlexMeasures/flexmeasures/pull/960>`_]
* Allow showing beliefs (plot and file export) via the CLI for sensors with non-unique names [see `PR #947 <https://github.com/FlexMeasures/flexmeasures/pull/947>`_]
* Added Redis credentials to the Docker Compose configuration for the web server to ensure proper interaction with the Redis queue [see `PR #945 <https://github.com/FlexMeasures/flexmeasures/pull/945>`_]
* Fix API version listing (GET /api/v3_0) for hosts running on Python 3.8 [see `PR #917 <https://github.com/FlexMeasures/flexmeasures/pull/917>`_ and `PR #950 <https://github.com/FlexMeasures/flexmeasures/pull/950>`_]
* Fix the validation of the option ``--parent-asset`` of command ``flexmeasures add asset`` [see `PR #959 <https://github.com/FlexMeasures/flexmeasures/pull/959>`_]


v0.18.0 | December 23, 2023
============================

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/018-better-use-of-future-knowledge/>`__.

.. warning:: Upgrading to this version requires running ``flexmeasures db upgrade`` (you can create a backup first with ``flexmeasures db-ops dump``). If this fails, update to ``flexmeasures==0.18.1`` first (and then run ``flexmeasures db upgrade``).

New features
-------------
* Better navigation experience through listings (sensors / assets / users / accounts) in the :abbr:`UI (user interface)`, by heading to the selected entity upon a click (or CTRL + click) anywhere within a row [see `PR #923 <https://github.com/FlexMeasures/flexmeasures/pull/923>`_]
* Introduce a breadcrumb to navigate through assets and sensor pages using its child-parent relationship [see `PR #930 <https://github.com/FlexMeasures/flexmeasures/pull/930>`_]
* Define device-level power constraints as sensors to create schedules with changing power limits [see `PR #897 <https://github.com/FlexMeasures/flexmeasures/pull/897>`_]
* Allow to provide external storage usage or gain components using the ``soc-usage`` and ``soc-gain`` fields of the ``flex-model`` [see `PR #906 <https://github.com/FlexMeasures/flexmeasures/pull/906>`_]
* Define time-varying charging and discharging efficiencies as sensors or as constant values which allows to define the :abbr:`COP (coefficient of performance)` [see `PR #933 <https://github.com/FlexMeasures/flexmeasures/pull/933>`_]

Infrastructure / Support
------------------------
* Align database and models of ``annotations``, ``data_sources``, and ``timed_belief`` [see `PR #929 <https://github.com/FlexMeasures/flexmeasures/pull/929>`_]
* New documentation section on constructing a flex model for :abbr:`V2G (vehicle-to-grid)` [see `PR #885 <https://github.com/FlexMeasures/flexmeasures/pull/885>`_]
* Allow charts in plugins to show currency codes (such as EUR) as currency symbols (€) [see `PR #922 <https://github.com/FlexMeasures/flexmeasures/pull/922>`_]
* Remove obsolete database tables ``price``, ``power``, ``market``, ``market_type``, ``weather``, ``asset``, and ``weather_sensor`` [see `PR #921 <https://github.com/FlexMeasures/flexmeasures/pull/921>`_]
* New flexmeasures configuration setting ``FLEXMEASURES_ENFORCE_SECURE_CONTENT_POLICY`` for upgrading insecure `http` requests to secured requests `https` [see `PR #920 <https://github.com/FlexMeasures/flexmeasures/pull/920>`_]

Bugfixes
-----------
* Give ``admin-reader`` role access to the RQ Scheduler dashboard [see `PR #901 <https://github.com/FlexMeasures/flexmeasures/pull/901>`_]
* Assets without a geographical position (i.e. no lat/lng coordinates) can be edited through the UI [see `PR #924 <https://github.com/FlexMeasures/flexmeasures/pull/924>`_]


v0.17.1 | December 7, 2023
============================

Bugfixes
-----------
* Show `Assets`, `Users`, `Tasks` and `Accounts` pages in the navigation bar for the ``admin-reader`` role [see `PR #900 <https://github.com/FlexMeasures/flexmeasures/pull/900>`_]
* Reduce worker logs when datetime exceeds the end of the schedule [see `PR #918 <https://github.com/FlexMeasures/flexmeasures/pull/918>`_]
* Fix infeasible problem due to incorrect estimation of the big-M value [see `PR #905 <https://github.com/FlexMeasures/flexmeasures/pull/905>`_]
* [Incomplete fix; full fix in v0.18.1] Fix API version listing (GET /api/v3_0) for hosts running on Python 3.8 [see `PR #917 <https://github.com/FlexMeasures/flexmeasures/pull/917>`_]


v0.17.0 | November 8, 2023
============================

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/017-consultancy/>`__.

.. warning:: Upgrading to this version requires running ``flexmeasures db upgrade`` (you can create a backup first with ``flexmeasures db-ops dump``).

New features
-------------
- Different site-level production and consumption limits can be defined for the storage scheduler via the API (``flex-context``) or via asset attributes [see `PR #884 <https://github.com/FlexMeasures/flexmeasures/pull/884>`_]
- Scheduling data better distinguishes (e.g. in chart tooltips) when a schedule was the result of a fallback mechanism, by splitting off the fallback mechanism from the main scheduler (as a separate job) [see `PR #846 <https://github.com/FlexMeasures/flexmeasures/pull/846>`_]
- New accounts can set a consultancy relationship with another account to give read access to external consultants [see `PR #877 <https://github.com/FlexMeasures/flexmeasures/pull/877>`_ and `PR #892 <https://github.com/FlexMeasures/flexmeasures/pull/892>`_]

Infrastructure / Support
------------------------
- Introduce a new one-to-many relation between assets, allowing the definition of an asset's parent (which is also an asset), which leads to a hierarchical relationship that enables assets to be related in a structured manner [see `PR #855 <https://github.com/FlexMeasures/flexmeasures/pull/855>`_ and `PR #874 <https://github.com/FlexMeasures/flexmeasures/pull/874>`_]
- Introduce a new format for the output of ``Scheduler`` to prepare for multiple outputs [see `PR #879 <https://github.com/FlexMeasures/flexmeasures/pull/879>`_]


v0.16.1 | October 2, 2023
============================

Bugfixes
-----------
* Fix infeasible problem due to incorrect parsing of :abbr:`SoC (state of charge)` units of the ``soc-minima`` and ``soc-maxima`` fields within the ``flex-model`` field [see `PR #864 <https://github.com/FlexMeasures/flexmeasures/pull/864>`_]


v0.16.0 | September 27, 2023
============================

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/016-profitloss-reporter/>`__.

New features
-------------
* Introduce new reporter to compute profit/loss due to electricity flows: ``ProfitOrLossReporter`` [see `PR #808 <https://github.com/FlexMeasures/flexmeasures/pull/808>`_ and `PR #844 <https://github.com/FlexMeasures/flexmeasures/pull/844>`_]
* Charts visible in the UI can be exported to PNG or SVG formats in a more automated fashion, using the new CLI command flexmeasures show chart [see `PR #833 <https://github.com/FlexMeasures/flexmeasures/pull/833>`_]
* Chart data visible in the UI can be exported to CSV format [see `PR #849 <https://github.com/FlexMeasures/flexmeasures/pull/849>`_]
* Sensor charts showing instantaneous observations can be interpolated by setting the ``interpolate`` sensor attribute to one of the `supported Vega-Lite interpolation methods <https://vega.github.io/vega-lite/docs/area.html#properties>`_ [see `PR #851 <https://github.com/FlexMeasures/flexmeasures/pull/851>`_]
* API users can ask for a schedule to take into account an explicit ``power-capacity`` (flex-model) and/or ``site-power-capacity`` (flex-context), thereby overriding any existing defaults for their asset [see `PR #850 <https://github.com/FlexMeasures/flexmeasures/pull/850>`_]
* API users (and hosts) are warned in case a fallback scheduling policy has been used to create their schedule (as part of the the `[GET] /sensors/<id>/schedules/<uuid>` response message) [see `PR #859 <https://github.com/FlexMeasures/flexmeasures/pull/859>`_]

Infrastructure / Support
------------------------
* Allow additional datetime conversions to quantitative time units, specifically, from timezone-naive and/or dayfirst datetimes, which can be useful when importing data [see `PR #831 <https://github.com/FlexMeasures/flexmeasures/pull/831>`_]
* Add a new tutorial to explain the use of the ``AggregatorReporter`` to compute the headroom and the ``ProfitOrLossReporter`` to compute the cost of running a process [see `PR #825 <https://github.com/FlexMeasures/flexmeasures/pull/825>`_ and `PR #856 <https://github.com/FlexMeasures/flexmeasures/pull/856>`_]
* Updated admin dashboard for inspecting asynchronous tasks (scheduling, forecasting, reporting, etc.), and improved performance and security of the server by upgrading Flask and Flask extensions [see `PR #838 <https://github.com/FlexMeasures/flexmeasures/pull/838>`_]
* Script to update dependencies across supported Python versions [see `PR #843 <https://github.com/FlexMeasures/flexmeasures/pull/843>`_]
* Test all supported Python versions in our CI pipeline (GitHub Actions) [see `PR #847 <https://github.com/FlexMeasures/flexmeasures/pull/847>`_]
* Have our CI pipeline (GitHub Actions) build the Docker image and make a schedule [see `PR #800 <https://github.com/FlexMeasures/flexmeasures/pull/800>`_]
* Updated documentation on the consequences of setting the ``FLEXMEASURES_MODE`` config setting [see `PR #857 <https://github.com/FlexMeasures/flexmeasures/pull/857>`_]
* Implement cache-busting to avoid the need for users to hard refresh the browser when new JavaScript functionality is added to the :abbr:`UI (user interface)` in a new FlexMeasures version [see `PR #860 <https://github.com/FlexMeasures/flexmeasures/pull/860>`_]


v0.15.2 | October 2, 2023
============================

Bugfixes
-----------
* Fix infeasible problem due to incorrect parsing of :abbr:`SoC (state of charge)` units of the ``soc-minima`` and ``soc-maxima`` fields within the ``flex-model`` field [see `PR #864 <https://github.com/FlexMeasures/flexmeasures/pull/864>`_]


v0.15.1 | August 28, 2023
============================

Bugfixes
-----------
* Fix infeasible problem due to floating point error in :abbr:`SoC (state of charge)` targets [see `PR #832 <https://github.com/FlexMeasures/flexmeasures/pull/832>`_]
* Use the ``source`` to filter beliefs in the ``AggregatorReporter`` and fix the case of having multiple sources [see `PR #819 <https://github.com/FlexMeasures/flexmeasures/pull/819>`_]
* Disable HiGHS logs on the standard output when ``LOGGING_LEVEL=INFO`` [see `PR #824 <https://github.com/FlexMeasures/flexmeasures/pull/824>`_ and `PR #826 <https://github.com/FlexMeasures/flexmeasures/pull/826>`_]
* Fix showing sensor data on the asset page of public assets, and searching for annotations on public assets [see `PR #830 <https://github.com/FlexMeasures/flexmeasures/pull/830>`_]
* Make the command ``flexmeasures add schedule for-storage`` to pass the soc-target timestamp to the flex model as strings instead of ``pd.Timestamp`` [see `PR #834 <https://github.com/FlexMeasures/flexmeasures/pull/834>`_]


v0.15.0 | August 9, 2023
============================

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/015-process-scheduling-heatmap/>`__.


.. warning:: Upgrading to this version requires running ``flexmeasures db upgrade`` (you can create a backup first with ``flexmeasures db-ops dump``).

.. warning:: Upgrading to this version requires installing the LP/MILP solver HiGHS using ``pip install highspy``.

.. warning:: If your server is running in play mode (``FLEXMEASURES_MODE = "play"``), users will be able to see sensor data from any account [see `PR #740 <https://www.github.com/FlexMeasures/flexmeasures/pull/740>`_].

New features
-------------
* Add ``ProcessScheduler`` class to optimize the starting time of processes one of the policies developed (``INFLEXIBLE``, ``SHIFTABLE`` and ``BREAKABLE``), accessible via the CLI command ``flexmeasures add schedule for-process`` [see `PR #729 <https://www.github.com/FlexMeasures/flexmeasures/pull/729>`_ and `PR #768 <https://www.github.com/FlexMeasures/flexmeasures/pull/768>`_]
* Users can select a new chart type (daily heatmap) on the sensor page of the UI, showing how sensor values are distributed over the time of day [see `PR #715 <https://www.github.com/FlexMeasures/flexmeasures/pull/715>`_]
* Added API endpoints `[GET] /sensors/<id>` for fetching a single sensor, `[POST] /sensors` for adding a sensor, `/sensors/<id>` (PATCH) for updating a sensor and `/sensors/<id>` (DELETE) for deleting a sensor [see `PR #759 <https://www.github.com/FlexMeasures/flexmeasures/pull/759>`_] and [see `PR #767 <https://www.github.com/FlexMeasures/flexmeasures/pull/767>`_] and [see `PR #773 <https://www.github.com/FlexMeasures/flexmeasures/pull/773>`_] and [see `PR #784 <https://www.github.com/FlexMeasures/flexmeasures/pull/784>`_]
* Users are warned in the UI on when the data they are seeing includes one or more :abbr:`DST (Daylight Saving Time)` transitions, and heatmaps (see previous feature) visualize these transitions intuitively [see `PR #723 <https://www.github.com/FlexMeasures/flexmeasures/pull/723>`_]
* Allow deleting multiple sensors with a single call to ``flexmeasures delete sensor`` by passing the ``--id`` option multiple times [see `PR #734 <https://www.github.com/FlexMeasures/flexmeasures/pull/734>`_]
* Make it a lot easier to read off the color legend on the asset page, especially when showing many sensors, as they will now be ordered from top to bottom in the same order as they appear in the chart (as defined in the ``sensors_to_show`` attribute), rather than alphabetically [see `PR #742 <https://www.github.com/FlexMeasures/flexmeasures/pull/742>`_]
* Users on FlexMeasures servers in play mode (``FLEXMEASURES_MODE = "play"``) can use the ``sensors_to_show`` attribute to show any sensor on their asset pages, rather than only sensors registered to assets in their own account or to public assets [see `PR #740 <https://www.github.com/FlexMeasures/flexmeasures/pull/740>`_]
* Having percentages within the [0, 100] domain is such a common use case that we now always include it in sensor charts with % units, making it easier to read off individual charts and also to compare across charts [see `PR #739 <https://www.github.com/FlexMeasures/flexmeasures/pull/739>`_]
* The ``DataSource`` table now allows storing arbitrary attributes as a JSON (without content validation), similar to the ``Sensor`` and ``GenericAsset`` tables [see `PR #750 <https://www.github.com/FlexMeasures/flexmeasures/pull/750>`_]
* Users will be able to see (e.g. in the UI) exactly which reporter created the report (saved as sensor data), and hosts will be able to identify exactly which configuration was used to create a given report [see `PR #751 <https://www.github.com/FlexMeasures/flexmeasures/pull/751>`_ and `PR #788 <https://www.github.com/FlexMeasures/flexmeasures/pull/788>`_]
* The CLI ``flexmeasures add report`` now allows passing ``config`` and ``parameters`` in YAML format as files or editable via the system's default editor [see `PR #752 <https://www.github.com/FlexMeasures/flexmeasures/pull/752>`_ and `PR #788 <https://www.github.com/FlexMeasures/flexmeasures/pull/788>`_]
* The CLI now allows to set lists and dicts as asset & sensor attributes (formerly only single values) [see `PR #762 <https://www.github.com/FlexMeasures/flexmeasures/pull/762>`_]

Bugfixes
-----------
* Add binary constraint to avoid energy leakages during periods with negative prices [see `PR #770 <https://www.github.com/FlexMeasures/flexmeasures/pull/770>`_]

Infrastructure / Support
------------------------
* Add support for profiling Flask API calls using ``pyinstrument`` (if installed). Can be enabled by setting the environment variable ``FLEXMEASURES_PROFILE_REQUESTS`` to ``True`` [see `PR #722 <https://www.github.com/FlexMeasures/flexmeasures/pull/722>`_]
* The endpoint `[POST] /health/ready <api/v3_0.html#get--api-v3_0-health-ready>`_ returns the status of the Redis connection, if configured [see `PR #699 <https://www.github.com/FlexMeasures/flexmeasures/pull/699>`_]
* Document the ``device_scheduler`` linear program [see `PR #764 <https://www.github.com/FlexMeasures/flexmeasures/pull/764>`_]
* Add support for `HiGHS <https://highs.dev/>`_ solver [see `PR #766 <https://www.github.com/FlexMeasures/flexmeasures/pull/766>`_]
* Add support for installing FlexMeasures under Python 3.11 [see `PR #771 <https://www.github.com/FlexMeasures/flexmeasures/pull/771>`_]
* Start keeping sets of pinned requirements per supported Python version, which also fixes recent Docker build problem [see `PR #776 <https://www.github.com/FlexMeasures/flexmeasures/pull/776>`_]
* Removed obsolete code dealing with deprecated data models (e.g. assets, markets and weather sensors), and sunset the fm0 scheme for entity addresses [see `PR #695 <https://www.github.com/FlexMeasures/flexmeasures/pull/695>`_ and `project 11 <https://www.github.com/FlexMeasures/flexmeasures/projects/11>`_]


v0.14.3 | October 2, 2023
============================

Bugfixes
-----------
* Fix infeasible problem due to incorrect parsing of :abbr:`SoC (state of charge)` units of the ``soc-minima`` and ``soc-maxima`` fields within the ``flex-model`` field [see `PR #864 <https://github.com/FlexMeasures/flexmeasures/pull/864>`_]


v0.14.2 | July 25, 2023
============================

Bugfixes
-----------
* The error handling for infeasible constraints in ``storage.py`` was given too many arguments, which caused the response from the API to be unhelpful when a schedule was requested with infeasible constraints [see `PR #758 <https://github.com/FlexMeasures/flexmeasures/pull/758>`_]


v0.14.1 | June 26, 2023
============================

Bugfixes
-----------
* Relax constraint validation of ``StorageScheduler`` to accommodate violations caused by floating point precision [see `PR #731 <https://www.github.com/FlexMeasures/flexmeasures/pull/731>`_]
* Avoid saving any :abbr:`NaN (not a number)` values to the database, when calling ``flexmeasures add report`` [see `PR #735 <https://www.github.com/FlexMeasures/flexmeasures/pull/735>`_]
* Fix browser console error when loading asset or sensor page with only a single data point [see `PR #732 <https://www.github.com/FlexMeasures/flexmeasures/pull/732>`_]
* Fix showing multiple sensors with bare 3-letter currency code as their units (e.g. EUR) in one chart [see `PR #738 <https://www.github.com/FlexMeasures/flexmeasures/pull/738>`_]
* Fix defaults for the ``--start-offset`` and ``--end-offset`` options to ``flexmeasures add report``, which weren't being interpreted in the local timezone of the reporting sensor [see `PR #744 <https://www.github.com/FlexMeasures/flexmeasures/pull/744>`_]
* Relax constraint for overlaying plot traces for sensors with various resolutions, making it possible to show e.g. two price sensors in one chart, where one of them records hourly prices and the other records quarter-hourly prices [see `PR #743 <https://www.github.com/FlexMeasures/flexmeasures/pull/743>`_]
* Resolve bug where different page loads would potentially influence the time axis of each other's charts, by avoiding mutation of shared field definitions [see `PR #746 <https://www.github.com/FlexMeasures/flexmeasures/pull/746>`_]


v0.14.0 | June 15, 2023
============================

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/014-reporting-power/>`__.

New features
-------------
* Allow setting a storage efficiency using the new ``storage-efficiency`` field when calling `[POST] /sensors/<id>/schedules/trigger` through the API (within the ``flex-model`` field), or when calling ``flexmeasures add schedule for-storage`` through the CLI [see `PR #679 <https://www.github.com/FlexMeasures/flexmeasures/pull/679>`_]
* Allow setting multiple :abbr:`SoC (state of charge)` maxima and minima constraints for the ``StorageScheduler``, using the new ``soc-minima`` and ``soc-maxima`` fields when calling `[POST] /sensors/<id>/schedules/trigger` through the API (within the ``flex-model`` field) [see `PR #680 <https://www.github.com/FlexMeasures/flexmeasures/pull/680>`_]
* New CLI command ``flexmeasures add report`` to calculate a custom report from sensor data and save the results to the database, with the option to export them to a CSV or Excel file [see `PR #659 <https://www.github.com/FlexMeasures/flexmeasures/pull/659>`_]
* New CLI commands ``flexmeasures show reporters`` and ``flexmeasures show schedulers`` to list available reporters and schedulers, respectively, including any defined in registered plugins [see `PR #686 <https://www.github.com/FlexMeasures/flexmeasures/pull/686>`_ and `PR #708 <https://github.com/FlexMeasures/flexmeasures/pull/708>`_]
* Allow creating public assets through the CLI, which are available to all users [see `PR #727 <https://github.com/FlexMeasures/flexmeasures/pull/727>`_]

Bugfixes
-----------
* Fix charts not always loading over https in secured scenarios [see `PR #716 <https://www.github.com/FlexMeasures/flexmeasures/pull/716>`_]

Infrastructure / Support
------------------------
* Introduction of the classes ``Reporter``, ``PandasReporter`` and ``AggregatorReporter`` to help customize your own reporter functions (experimental) [see `PR #641 <https://www.github.com/FlexMeasures/flexmeasures/pull/641>`_ and `PR #712 <https://www.github.com/FlexMeasures/flexmeasures/pull/712>`_]
* The setting ``FLEXMEASURES_PLUGINS`` can be set as environment variable now (as a comma-separated list) [see `PR #660 <https://www.github.com/FlexMeasures/flexmeasures/pull/660>`_]
* Packaging was modernized to stop calling setup.py directly [see `PR #671 <https://www.github.com/FlexMeasures/flexmeasures/pull/671>`_]
* Remove API versions 1.0, 1.1, 1.2, 1.3 and 2.0, while making sure that sunset endpoints keep returning ``HTTP status 410 (Gone)`` responses [see `PR #667 <https://www.github.com/FlexMeasures/flexmeasures/pull/667>`_ and `PR #717 <https://www.github.com/FlexMeasures/flexmeasures/pull/717>`_]
* Support Pandas 2 [see `PR #673 <https://www.github.com/FlexMeasures/flexmeasures/pull/673>`_]
* Add code documentation from package structure and docstrings to official docs [see `PR #698 <https://www.github.com/FlexMeasures/flexmeasures/pull/698>`_]

.. warning:: The setting ``FLEXMEASURES_PLUGIN_PATHS`` has been deprecated since v0.7. It has now been sunset. Please replace it with :ref:`plugin-config`.


v0.13.3 | June 10, 2023
=======================

Bugfixes
---------
* Fix forwarding arguments in deprecated util function [see `PR #719 <https://github.com/FlexMeasures/flexmeasures/pull/719>`_]


v0.13.2 | June 9, 2023
=======================

Bugfixes
---------
* Fix failing to save results of scheduling and reporting on subsequent calls for the same time period [see `PR #709 <https://github.com/FlexMeasures/flexmeasures/pull/709>`_]


v0.13.1 | May 12, 2023
=======================

Bugfixes
---------
* ``@deprecated`` not returning the output of the decorated function [see `PR #678 <https://www.github.com/FlexMeasures/flexmeasures/pull/678>`_]


v0.13.0 | May 1, 2023
============================

.. warning:: Sunset notice for API versions 1.0, 1.1, 1.2, 1.3 and 2.0: after upgrading to ``flexmeasures==0.13``, users of these API versions may receive ``HTTP status 410 (Gone)`` responses.
             See the `documentation for deprecation and sunset <https://flexmeasures.readthedocs.io/latest/api/introduction.html#deprecation-and-sunset>`_.
             The relevant endpoints have been deprecated since ``flexmeasures==0.12``.

.. warning:: The API endpoint (`[POST] /sensors/(id)/schedules/trigger <api/v3_0.html#post--api-v3_0-sensors-id-schedules-trigger>`_) to make new schedules sunsets the deprecated (since v0.12) storage flexibility parameters (they move to the ``flex-model`` parameter group), as well as the parameters describing other sensors (they move to ``flex-context``).

.. warning:: Upgrading to this version requires running ``flexmeasures db upgrade`` (you can create a backup first with ``flexmeasures db-ops dump``).

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/013-overlay-charts/>`__.

New features
-------------
* Keyboard control over replay [see `PR #562 <https://www.github.com/FlexMeasures/flexmeasures/pull/562>`_]
* Overlay charts (e.g. power profiles) on the asset page using the ``sensors_to_show`` attribute, and distinguish plots by source (different trace), sensor (different color) and source type (different stroke dash) [see `PR #534 <https://www.github.com/FlexMeasures/flexmeasures/pull/534>`_]
* The ``FLEXMEASURES_MAX_PLANNING_HORIZON`` config setting can also be set as an integer number of planning steps rather than just as a fixed duration, which makes it possible to schedule further ahead in coarser time steps [see `PR #583 <https://www.github.com/FlexMeasures/flexmeasures/pull/583>`_]
* Different text styles for CLI output for errors, warnings or success messages [see `PR #609 <https://www.github.com/FlexMeasures/flexmeasures/pull/609>`_]
* Added API endpoints and webpages `/accounts` and `/accounts/<id>` to list accounts and show an overview of the assets, users and account roles of an account [see `PR #605 <https://github.com/FlexMeasures/flexmeasures/pull/605>`_]
* Avoid redundantly recomputing jobs that are triggered without a relevant state change, where the ``FLEXMEASURES_JOB_CACHE_TTL`` config setting defines the time in which the jobs with the same arguments are not being recomputed [see `PR #616 <https://www.github.com/FlexMeasures/flexmeasures/pull/616>`_]

Bugfixes
-----------
* Fix copy button on tutorials and other documentation, so that only commands are copied and no output or comments [see `PR #636 <https://www.github.com/FlexMeasures/flexmeasures/pull/636>`_]
* GET `/api/v3_0/assets/public` should ask for token authentication and not forward to login page [see `PR #649 <https://www.github.com/FlexMeasures/flexmeasures/pull/649>`_]

Infrastructure / Support
------------------------
* Support blackout tests for sunset API versions [see `PR #651 <https://www.github.com/FlexMeasures/flexmeasures/pull/651>`_]
* Sunset API versions 1.0, 1.1, 1.2, 1.3 and 2.0 [see `PR #650 <https://www.github.com/FlexMeasures/flexmeasures/pull/650>`_]
* Sunset several API fields for `[POST] /sensors/<id>/schedules/trigger` that have moved into the ``flex-model`` or ``flex-context`` fields [see `PR #580 <https://www.github.com/FlexMeasures/flexmeasures/pull/580>`_]
* Fix broken ``make show-data-model`` command [see `PR #638 <https://www.github.com/FlexMeasures/flexmeasures/pull/638>`_]
* Bash script for a clean database to run toy-tutorial by using ``make clean-db db_name=database_name`` command [see `PR #640 <https://github.com/FlexMeasures/flexmeasures/pull/640>`_]


v0.12.3 | February 28, 2023
============================

Bugfixes
-----------
- Fix premature deserialization of ``flex-context`` field for `[POST] /sensors/<id>/schedules/trigger` [see `PR #593 <https://www.github.com/FlexMeasures/flexmeasures/pull/593>`_]


v0.12.2 | February 4, 2023
============================

Bugfixes
-----------
* Fix CLI command ``flexmeasures schedule for-storage`` without ``--as-job`` flag [see `PR #589 <https://www.github.com/FlexMeasures/flexmeasures/pull/589>`_]


v0.12.1 | January 12, 2023
============================

Bugfixes
-----------
* Fix validation of (deprecated) API parameter ``roundtrip-efficiency`` [see `PR #582 <https://www.github.com/FlexMeasures/flexmeasures/pull/582>`_]


v0.12.0 | January 4, 2023
============================

.. warning:: After upgrading to ``flexmeasures==0.12``, users of API versions 1.0, 1.1, 1.2, 1.3 and 2.0 will receive ``"Deprecation"`` and ``"Sunset"`` response headers, and warnings are logged for FlexMeasures hosts whenever users call API endpoints in these deprecated API versions.
             The relevant endpoints are planned to become unresponsive in ``flexmeasures==0.13``.

.. warning:: Upgrading to this version requires running ``flexmeasures db upgrade`` (you can create a backup first with ``flexmeasures db-ops dump``).

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/012-replay-custom-scheduling/>`__.

New features
-------------
* Hit the replay button to visually replay what happened, available on the sensor and asset pages [see `PR #463 <https://www.github.com/FlexMeasures/flexmeasures/pull/463>`_ and `PR #560 <https://www.github.com/FlexMeasures/flexmeasures/pull/560>`_]
* Ability to provide your own custom scheduling function [see `PR #505 <https://www.github.com/FlexMeasures/flexmeasures/pull/505>`_]
* Visually distinguish forecasts/schedules (dashed lines) from measurements (solid lines), and expand the tooltip with timing info regarding the forecast/schedule horizon or measurement lag [see `PR #503 <https://www.github.com/FlexMeasures/flexmeasures/pull/503>`_]
* The asset page also allows to show sensor data from other assets that belong to the same account [see `PR #500 <https://www.github.com/FlexMeasures/flexmeasures/pull/500>`_]
* The CLI command ``flexmeasures monitor latest-login`` supports to check if (bot) users who are expected to contact FlexMeasures regularly (e.g. to send data) fail to do so [see `PR #541 <https://www.github.com/FlexMeasures/flexmeasures/pull/541>`_]
* The CLI command ``flexmeasures show beliefs`` supports showing beliefs data in a custom resolution and/or timezone, and also saving the shown beliefs data to a CSV file [see `PR #519 <https://www.github.com/FlexMeasures/flexmeasures/pull/519>`_]
* Improved import of time series data from CSV file: 1) drop duplicate records with warning, 2) allow configuring which column contains explicit recording times for each data point (use case: import forecasts) [see `PR #501 <https://www.github.com/FlexMeasures/flexmeasures/pull/501>`_], 3) localize timezone naive data, 4) support reading in datetime and timedelta values, 5) remove rows with NaN values, and 6) filter by values in specific columns [see `PR #521 <https://www.github.com/FlexMeasures/flexmeasures/pull/521>`_]
* Filter data by source in the API endpoint `[GET] /sensors/data` [see `PR #543 <https://www.github.com/FlexMeasures/flexmeasures/pull/543>`_]
* Allow posting ``null`` values to `[POST] /sensors/data` to correctly space time series that include missing values (the missing values are not stored) [see `PR #549 <https://www.github.com/FlexMeasures/flexmeasures/pull/549>`_]
* Allow setting a custom planning horizon when calling `[POST] /sensors/<id>/schedules/trigger`, using the new ``duration`` field [see `PR #568 <https://www.github.com/FlexMeasures/flexmeasures/pull/568>`_]
* New resampling functionality for instantaneous sensor data: 1) ``flexmeasures show beliefs`` can now handle showing (and saving) instantaneous sensor data and non-instantaneous sensor data together, and 2) the API endpoint `[GET] /sensors/data` now allows fetching instantaneous sensor data in a custom frequency, by using the "resolution" field [see `PR #542 <https://www.github.com/FlexMeasures/flexmeasures/pull/542>`_]

Bugfixes
-----------
* The CLI command ``flexmeasures show beliefs`` now supports plotting time series data that includes NaN values, and provides better support for plotting multiple sensors that do not share the same unit [see `PR #516 <https://www.github.com/FlexMeasures/flexmeasures/pull/516>`_ and `PR #539 <https://www.github.com/FlexMeasures/flexmeasures/pull/539>`_]
* Fixed JSON wrapping of return message for `[GET] /sensors/data` [see `PR #543 <https://www.github.com/FlexMeasures/flexmeasures/pull/543>`_]
* Consistent CLI/UI support for asset lat/lng positions up to 7 decimal places (previously the UI rounded to 4 decimal places, whereas the CLI allowed more than 4) [see `PR #522 <https://www.github.com/FlexMeasures/flexmeasures/pull/522>`_]
* Stop trimming the planning window in response to price availability, which is a problem when :abbr:`SoC (state of charge)` targets occur outside of the available price window, by making a simplistic assumption about future prices [see `PR #538 <https://www.github.com/FlexMeasures/flexmeasures/pull/538>`_]
* Faster loading of initial charts and calendar date selection [see `PR #533 <https://www.github.com/FlexMeasures/flexmeasures/pull/533>`_]

Infrastructure / Support
------------------------
* Reduce size of Docker image (from 2GB to 1.4GB) [see `PR #512 <https://www.github.com/FlexMeasures/flexmeasures/pull/512>`_]
* Allow extra requirements to be freshly installed when running ``docker-compose up`` [see `PR #528 <https://www.github.com/FlexMeasures/flexmeasures/pull/528>`_]
* Remove bokeh dependency and obsolete UI views [see `PR #476 <https://www.github.com/FlexMeasures/flexmeasures/pull/476>`_]
* Fix ``flexmeasures db-ops dump`` and ``flexmeasures db-ops restore`` not working in docker containers [see `PR #530 <https://www.github.com/FlexMeasures/flexmeasures/pull/530>`_] and incorrectly reporting a success when ``pg_dump`` and ``pg_restore`` are not installed [see `PR #526 <https://www.github.com/FlexMeasures/flexmeasures/pull/526>`_]
* Plugins can save BeliefsSeries, too, instead of just BeliefsDataFrames [see `PR #523 <https://www.github.com/FlexMeasures/flexmeasures/pull/523>`_]
* Improve documentation and code w.r.t. storage flexibility modelling ― prepare for handling other schedulers & merge battery and car charging schedulers [see `PR #511 <https://www.github.com/FlexMeasures/flexmeasures/pull/511>`_, `PR #537 <https://www.github.com/FlexMeasures/flexmeasures/pull/537>`_ and `PR #566 <https://www.github.com/FlexMeasures/flexmeasures/pull/566>`_]
* Revised strategy for removing unchanged beliefs when saving data: retain the oldest measurement (ex-post belief), too [see `PR #518 <https://www.github.com/FlexMeasures/flexmeasures/pull/518>`_]
* Scheduling test for maximizing self-consumption, and improved time series db queries for fixed tariffs (and other long-term constants) [see `PR #532 <https://www.github.com/FlexMeasures/flexmeasures/pull/532>`_]
* Clean up table formatting for ``flexmeasures show`` CLI commands [see `PR #540 <https://www.github.com/FlexMeasures/flexmeasures/pull/540>`_]
* Add ``"Deprecation"`` and ``"Sunset"`` response headers for API users of deprecated API versions, and log warnings for FlexMeasures hosts when users still use them [see `PR #554 <https://www.github.com/FlexMeasures/flexmeasures/pull/554>`_ and `PR #565 <https://www.github.com/FlexMeasures/flexmeasures/pull/565>`_]
* Explain how to avoid potential ``SMTPRecipientsRefused`` errors when using FlexMeasures in combination with a mail server [see `PR #558 <https://www.github.com/FlexMeasures/flexmeasures/pull/558>`_]
* Set a limit to the allowed planning window for API users, using the ``FLEXMEASURES_MAX_PLANNING_HORIZON`` setting [see `PR #568 <https://www.github.com/FlexMeasures/flexmeasures/pull/568>`_]

.. warning:: The API endpoint (`[POST] /sensors/(id)/schedules/trigger <api/v3_0.html#post--api-v3_0-sensors-id-schedules-trigger>`_) to make new schedules will (in v0.13) sunset the storage flexibility parameters (they move to the ``flex-model`` parameter group), as well as the parameters describing other sensors (they move to ``flex-context``).

.. warning:: The CLI command ``flexmeasures monitor tasks`` has been deprecated (it's being renamed to ``flexmeasures monitor last-run``). The old name will be sunset in version 0.13.

.. warning:: The CLI command ``flexmeasures add schedule`` has been renamed to ``flexmeasures add schedule for-storage``. The old name will be sunset in version 0.13.


v0.11.3 | November 2, 2022
============================

Bugfixes
-----------
* Fix scheduling with imperfect efficiencies, which resulted in exceeding the device's lower :abbr:`SoC (state of charge)` limit [see `PR #520 <https://www.github.com/FlexMeasures/flexmeasures/pull/520>`_]
* Fix scheduler for Charge Points when taking into account inflexible devices [see `PR #517 <https://www.github.com/FlexMeasures/flexmeasures/pull/517>`_]
* Prevent rounding asset lat/long positions to 4 decimal places when editing an asset in the UI [see `PR #522 <https://www.github.com/FlexMeasures/flexmeasures/pull/522>`_]


v0.11.2 | September 6, 2022
============================

Bugfixes
-----------
* Fix regression for sensors recording non-instantaneous values [see `PR #498 <https://www.github.com/FlexMeasures/flexmeasures/pull/498>`_]
* Fix broken auth check for creating assets with CLI [see `PR #497 <https://www.github.com/FlexMeasures/flexmeasures/pull/497>`_]


v0.11.1 | September 5, 2022
============================

Bugfixes
-----------
* Do not fail asset page if none of the sensors has any data [see `PR #493 <https://www.github.com/FlexMeasures/flexmeasures/pull/493>`_]
* Do not fail asset page if one of the shown sensors records instantaneous values [see `PR #491 <https://www.github.com/FlexMeasures/flexmeasures/pull/491>`_]


v0.11.0 | August 28, 2022
===========================

New features
-------------
* The asset page now shows the most relevant sensor data for the asset [see `PR #449 <https://www.github.com/FlexMeasures/flexmeasures/pull/449>`_]
* Individual sensor charts show available annotations [see `PR #428 <https://www.github.com/FlexMeasures/flexmeasures/pull/428>`_]
* New API options to further customize the optimization context for scheduling, including the ability to use different prices for consumption and production (feed-in) [see `PR #451 <https://www.github.com/FlexMeasures/flexmeasures/pull/451>`_]
* Admins can group assets by account on dashboard & assets page [see `PR #461 <https://www.github.com/FlexMeasures/flexmeasures/pull/461>`_]
* Collapsible side-panel (hover/swipe) used for date selection on sensor charts, and various styling improvements [see `PR #447 <https://www.github.com/FlexMeasures/flexmeasures/pull/447>`_ and `PR #448 <https://www.github.com/FlexMeasures/flexmeasures/pull/448>`_]
* Add CLI command ``flexmeasures jobs show-queues`` [see `PR #455 <https://www.github.com/FlexMeasures/flexmeasures/pull/455>`_]
* Switched from 12-hour AM/PM to 24-hour clock notation for time series chart axis labels [see `PR #446 <https://www.github.com/FlexMeasures/flexmeasures/pull/446>`_]
* Get data in a given resolution [see `PR #458 <https://www.github.com/FlexMeasures/flexmeasures/pull/458>`_]

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/011-better-data-views/>`__.

Bugfixes
-----------
* Do not fail asset page if entity addresses cannot be built [see `PR #457 <https://www.github.com/FlexMeasures/flexmeasures/pull/457>`_]
* Asynchronous reloading of a chart's dataset relies on that chart already having been embedded [see `PR #472 <https://www.github.com/FlexMeasures/flexmeasures/pull/472>`_]
* Time scale axes in sensor data charts now match the requested date range, rather than stopping at the edge of the available data [see `PR #449 <https://www.github.com/FlexMeasures/flexmeasures/pull/449>`_]
* The docker-based tutorial now works with UI on all platforms (port 5000 did not expose on MacOS) [see `PR #465 <https://www.github.com/FlexMeasures/flexmeasures/pull/465>`_]
* Fix interpretation of scheduling results in toy tutorial [see `PR #466 <https://www.github.com/FlexMeasures/flexmeasures/pull/466>`_ and `PR #475 <https://www.github.com/FlexMeasures/flexmeasures/pull/475>`_]
* Avoid formatting ``datetime.timedelta`` durations as nominal ISO durations [see `PR #459 <https://www.github.com/FlexMeasures/flexmeasures/pull/459>`_]
* Account admins cannot add assets to other accounts any more; and they are shown a button for asset creation in UI [see `PR #488 <https://www.github.com/FlexMeasures/flexmeasures/pull/488>`_]

Infrastructure / Support
------------------------
* Docker compose stack now with Redis worker queue [see `PR #455 <https://www.github.com/FlexMeasures/flexmeasures/pull/455>`_]
* Allow access tokens to be passed as env vars as well [see `PR #443 <https://www.github.com/FlexMeasures/flexmeasures/pull/443>`_]
* Queue workers can get initialised without a custom name and name collisions are handled [see `PR #455 <https://www.github.com/FlexMeasures/flexmeasures/pull/455>`_]
* New API endpoint to get public assets [see `PR #461 <https://www.github.com/FlexMeasures/flexmeasures/pull/461>`_]
* Allow editing an asset's JSON attributes through the UI [see `PR #474 <https://www.github.com/FlexMeasures/flexmeasures/pull/474>`_]
* Allow a custom message when monitoring latest run of tasks [see `PR #489 <https://www.github.com/FlexMeasures/flexmeasures/pull/489>`_]


v0.10.1 | August 12, 2022
===========================

Bugfixes
-----------
* Fix some UI styling regressions in e.g. color contrast and hover effects [see `PR #441 <https://www.github.com/FlexMeasures/flexmeasures/pull/441>`_]


v0.10.0 | May 8, 2022
===========================

New features
------------
* New design for FlexMeasures' UI back office [see `PR #425 <https://www.github.com/FlexMeasures/flexmeasures/pull/425>`_]
* Improve legibility of chart axes [see `PR #413 <https://www.github.com/FlexMeasures/flexmeasures/pull/413>`_]
* API provides health readiness check at /api/v3_0/health/ready [see `PR #416 <https://www.github.com/FlexMeasures/flexmeasures/pull/416>`_]

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/010-docker-styling/>`__.

Bugfixes
-----------
* Fix small problems in support for the admin-reader role & role-based authorization [see `PR #422 <https://www.github.com/FlexMeasures/flexmeasures/pull/422>`_]

Infrastructure / Support
------------------------
* Dockerfile to run FlexMeasures in container; also docker-compose file [see `PR #416 <https://www.github.com/FlexMeasures/flexmeasures/pull/416>`_]
* Unit conversion prefers shorter units in general [see `PR #415 <https://www.github.com/FlexMeasures/flexmeasures/pull/415>`_]
* Shorter CI builds in Github Actions by caching Python environment [see `PR #361 <https://www.github.com/FlexMeasures/flexmeasures/pull/361>`_]
* Allow to filter data by source using a tuple instead of a list [see `PR #421 <https://www.github.com/FlexMeasures/flexmeasures/pull/421>`_]


v0.9.4 | April 28, 2022
===========================

Bugfixes
--------
* Support checking validity of custom units (i.e. non-SI, non-currency units) [see `PR #424 <https://www.github.com/FlexMeasures/flexmeasures/pull/424>`_]


v0.9.3 | April 15, 2022
===========================

Bugfixes
--------
* Let registered plugins use CLI authorization [see `PR #411 <https://www.github.com/FlexMeasures/flexmeasures/pull/411>`_]


v0.9.2 | April 10, 2022
===========================

Bugfixes
--------
* Prefer unit conversions to short stock units [see `PR #412 <https://www.github.com/FlexMeasures/flexmeasures/pull/412>`_]
* Fix filter for selecting one deterministic belief per event, which was duplicating index levels [see `PR #414 <https://www.github.com/FlexMeasures/flexmeasures/pull/414>`_]


v0.9.1 | March 31, 2022
===========================

Bugfixes
--------
* Fix auth bug not masking locations of inaccessible assets on map [see `PR #409 <https://www.github.com/FlexMeasures/flexmeasures/pull/409>`_]
* Fix CLI auth check [see `PR #407 <https://www.github.com/FlexMeasures/flexmeasures/pull/407>`_]
* Fix resampling of sensor data for scheduling [see `PR #406 <https://www.github.com/FlexMeasures/flexmeasures/pull/406>`_]


v0.9.0 | March 25, 2022
===========================

.. warning:: Upgrading to this version requires running ``flexmeasures db upgrade`` (you can create a backup first with ``flexmeasures db-ops dump``).

New features
------------
* Three new CLI commands for cleaning up your database: delete 1) unchanged beliefs, 2) NaN values or 3) a sensor and all of its time series data [see `PR #328 <https://www.github.com/FlexMeasures/flexmeasures/pull/328>`_]
* Add CLI option to pass a data unit when reading in time series data from CSV, so data can automatically be converted to the sensor unit [see `PR #341 <https://www.github.com/FlexMeasures/flexmeasures/pull/341>`_]
* Add CLI option to specify custom strings that should be interpreted as NaN values when reading in time series data from CSV [see `PR #357 <https://www.github.com/FlexMeasures/flexmeasures/pull/357>`_]
* Add CLI commands ``flexmeasures add sensor``, ``flexmeasures add asset-type``, ``flexmeasures add beliefs`` (which were experimental features before) [see `PR #337 <https://www.github.com/FlexMeasures/flexmeasures/pull/337>`_]
* Add CLI commands for showing organisational structure [see `PR #339 <https://www.github.com/FlexMeasures/flexmeasures/pull/339>`_]
* Add CLI command for showing time series data [see `PR #379 <https://www.github.com/FlexMeasures/flexmeasures/pull/379>`_]
* Add CLI command for attaching annotations to assets: ``flexmeasures add holidays`` adds public holidays [see `PR #343 <https://www.github.com/FlexMeasures/flexmeasures/pull/343>`_]
* Add CLI command for resampling existing sensor data to new resolution [see `PR #360 <https://www.github.com/FlexMeasures/flexmeasures/pull/360>`_]
* Add CLI command to delete an asset, with its sensors and data [see `PR #395 <https://www.github.com/FlexMeasures/flexmeasures/pull/395>`_]
* Add CLI command to edit/add an attribute on an asset or sensor [see `PR #380 <https://www.github.com/FlexMeasures/flexmeasures/pull/380>`_]
* Add CLI command to add a toy account for tutorials and trying things [see `PR #368 <https://www.github.com/FlexMeasures/flexmeasures/pull/368>`_]
* Add CLI command to create a charging schedule [see `PR #372 <https://www.github.com/FlexMeasures/flexmeasures/pull/372>`_]
* Support for percent (%) and permille (‰) sensor units [see `PR #359 <https://www.github.com/FlexMeasures/flexmeasures/pull/359>`_]

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/090-cli-developer-power/>`__.

Infrastructure / Support
------------------------
* Plugins can import common FlexMeasures classes (like ``Asset`` and ``Sensor``) from a central place, using ``from flexmeasures import Asset, Sensor`` [see `PR #354 <https://www.github.com/FlexMeasures/flexmeasures/pull/354>`_]
* Adapt CLI command for entering some initial structure (``flexmeasures add structure``) to new datamodel [see `PR #349 <https://www.github.com/FlexMeasures/flexmeasures/pull/349>`_]
* Align documentation requirements with pip-tools [see `PR #384 <https://www.github.com/FlexMeasures/flexmeasures/pull/384>`_]
* Beginning API v3.0 - more REST-like, supporting assets, users and sensor data [see `PR #390 <https://www.github.com/FlexMeasures/flexmeasures/pull/390>`_ and `PR #392 <https://www.github.com/FlexMeasures/flexmeasures/pull/392>`_]


v0.8.0 | January 24, 2022
===========================

.. warning:: Upgrading to this version requires running ``flexmeasures db upgrade`` (you can create a backup first with ``flexmeasures db-ops dump``).
.. warning:: In case you use FlexMeasures for simulations using ``FLEXMEASURES_MODE = "play"``, allowing to overwrite data is now set separately using :ref:`overwrite-config`. Add ``FLEXMEASURES_ALLOW_DATA_OVERWRITE = True`` to your config settings to keep the old behaviour.
.. note:: v0.8.0 is doing much of the work we need to do to move to the new data model (see the `note on the data model transition <https://flexmeasures.readthedocs.io/v1.0.1/dev/note-on-datamodel-transition.html>`_). We hope to keep the migration steps for users very limited. One thing you'll notice is that we are copying over existing data to the new model (which will be kept in sync) with the ``db upgrade`` command (see warning above), which can take a few minutes.

New features
------------
* Bar charts of sensor data for individual sensors, that can be navigated using a calendar [see `PR #99 <https://www.github.com/FlexMeasures/flexmeasures/pull/99>`_ and `PR #290 <https://www.github.com/FlexMeasures/flexmeasures/pull/290>`_]
* Charts with sensor data can be requested in one of the supported [`vega-lite themes <https://github.com/vega/vega-themes#included-themes>`_] (incl. a dark theme) [see `PR #221 <https://www.github.com/FlexMeasures/flexmeasures/pull/221>`_]
* Mobile friendly (responsive) charts of sensor data, and such charts can be requested with a custom width and height [see `PR #313 <https://www.github.com/FlexMeasures/flexmeasures/pull/313>`_]
* Schedulers take into account round-trip efficiency if set [see `PR #291 <https://www.github.com/FlexMeasures/flexmeasures/pull/291>`_]
* Schedulers take into account min/max state of charge if set [see `PR #325 <https://www.github.com/FlexMeasures/flexmeasures/pull/325>`_]
* Fallback policies for charging schedules of batteries and Charge Points, in cases where the solver is presented with an infeasible problem [see `PR #267 <https://www.github.com/FlexMeasures/flexmeasures/pull/267>`_ and `PR #270 <https://www.github.com/FlexMeasures/flexmeasures/pull/270>`_]

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/080-better-scheduling-safer-data/>`__.

Deprecations
------------
* The Portfolio and Analytics views are deprecated [see `PR #321 <https://www.github.com/FlexMeasures/flexmeasures/pull/321>`_]

Bugfixes
-----------
* Fix recording time of schedules triggered by UDI events [see `PR #300 <https://www.github.com/FlexMeasures/flexmeasures/pull/300>`_]
* Set bar width of bar charts based on sensor resolution [see `PR #310 <https://www.github.com/FlexMeasures/flexmeasures/pull/310>`_]
* Fix bug in sensor data charts where data from multiple sources would be stacked, which incorrectly suggested that the data should be summed, whereas the data represents alternative beliefs [see `PR #228 <https://www.github.com/FlexMeasures/flexmeasures/pull/228>`_]

Infrastructure / Support
------------------------
* Account-based authorization, incl. new decorators for endpoints [see `PR #210 <https://www.github.com/FlexMeasures/flexmeasures/pull/210>`_]
* Central authorization policy which lets database models codify who can do what (permission-based) and relieve API endpoints from this [see `PR #234 <https://www.github.com/FlexMeasures/flexmeasures/pull/234>`_]
* Improve data specification for forecasting models using timely-beliefs data [see `PR #154 <https://www.github.com/FlexMeasures/flexmeasures/pull/154>`_]
* Properly attribute Mapbox and OpenStreetMap [see `PR #292 <https://www.github.com/FlexMeasures/flexmeasures/pull/292>`_]
* Allow plugins to register their custom config settings, so that FlexMeasures can check whether they are set up correctly [see `PR #230 <https://www.github.com/FlexMeasures/flexmeasures/pull/230>`_ and `PR #237 <https://www.github.com/FlexMeasures/flexmeasures/pull/237>`_]
* Add sensor method to obtain just its latest state (excl. forecasts) [see `PR #235 <https://www.github.com/FlexMeasures/flexmeasures/pull/235>`_]
* Migrate attributes of assets, markets and weather sensors to our new sensor model [see `PR #254 <https://www.github.com/FlexMeasures/flexmeasures/pull/254>`_ and `project 9 <https://www.github.com/FlexMeasures/flexmeasures/projects/9>`_]
* Migrate all time series data to our new sensor data model based on the `timely beliefs <https://github.com/SeitaBV/timely-beliefs>`_ lib [see `PR #286 <https://www.github.com/FlexMeasures/flexmeasures/pull/286>`_ and `project 9 <https://www.github.com/FlexMeasures/flexmeasures/projects/9>`_]
* Support the new asset model (which describes the organisational structure, rather than sensors and data) in UI and API - until the transition to our new data model is completed, the new API for assets is at `/api/dev/generic_assets` [see `PR #251 <https://www.github.com/FlexMeasures/flexmeasures/pull/251>`_ and `PR #290 <https://www.github.com/FlexMeasures/flexmeasures/pulls/290>`_]
* Internal search methods return most recent beliefs by default, also for charts, which can make them load a lot faster [see `PR #307 <https://www.github.com/FlexMeasures/flexmeasures/pull/307>`_ and `PR #312 <https://www.github.com/FlexMeasures/flexmeasures/pull/312>`_]
* Support unit conversion for posting sensor data [see `PR #283 <https://www.github.com/FlexMeasures/flexmeasures/pull/283>`_ and `PR #293 <https://www.github.com/FlexMeasures/flexmeasures/pull/293>`_]
* Improve the core device scheduler to support dealing with asymmetric efficiency losses of individual devices, and with asymmetric up and down prices for deviating from previous commitments (such as a different feed-in tariff) [see `PR #291 <https://www.github.com/FlexMeasures/flexmeasures/pull/291>`_]
* Stop automatically triggering forecasting jobs when API calls save nothing new to the database, thereby saving redundant computation [see `PR #303 <https://www.github.com/FlexMeasures/flexmeasures/pull/303>`_]


v0.7.1 | November 8, 2021
===========================

Bugfixes
-----------
* Fix device messages, which were mixing up older and more recent schedules [see `PR #231 <https://www.github.com/FlexMeasures/flexmeasures/pull/231>`_]


v0.7.0 | October 26, 2021
===========================

.. warning:: Upgrading to this version requires running ``flexmeasures db upgrade`` (you can create a backup first with ``flexmeasures db-ops dump``).
.. warning:: The config setting ``FLEXMEASURES_PLUGIN_PATHS`` has been renamed to ``FLEXMEASURES_PLUGINS``. The old name still works but is deprecated.

New features
------------
* Set a logo for the top left corner with the new ``FLEXMEASURES_MENU_LOGO_PATH`` setting [see `PR #184 <https://www.github.com/FlexMeasures/flexmeasures/pull/184>`_]
* Add an extra style-sheet which applies to all pages with the new ``FLEXMEASURES_EXTRA_CSS_PATH`` setting [see `PR #185 <https://www.github.com/FlexMeasures/flexmeasures/pull/185>`_]
* Data sources can be further distinguished by what model (and version) they ran [see `PR #215 <https://www.github.com/FlexMeasures/flexmeasures/pull/215>`_]
* Enable plugins to automate tests with app context [see `PR #220 <https://www.github.com/FlexMeasures/flexmeasures/pull/220>`_]

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/070-professional-plugins/>`__.

Bugfixes
-----------
* Fix users resetting their own password [see `PR #195 <https://www.github.com/FlexMeasures/flexmeasures/pull/195>`_]
* Fix scheduling for heterogeneous settings, for instance, involving sensors with different time zones and/or resolutions [see `PR #207 <https://www.github.com/FlexMeasures/flexmeasures/pull/207>`_]
* Fix `/sensors/<id>/chart` view [see `PR #223 <https://www.github.com/FlexMeasures/flexmeasures/pull/223>`_]

Infrastructure / Support
------------------------
* FlexMeasures plugins can be Python packages now, and we provide `a cookie-cutter template <https://github.com/FlexMeasures/flexmeasures-plugin-template>`_ for this approach [see `PR #182 <https://www.github.com/FlexMeasures/flexmeasures/pull/182>`_]
* Set default timezone for new users using the ``FLEXMEASURES_TIMEZONE`` config setting [see `PR #190 <https://www.github.com/FlexMeasures/flexmeasures/pull/190>`_]
* To avoid databases from filling up with irrelevant information, only beliefs data representing *changed beliefs are saved*, and *unchanged beliefs are dropped* [see `PR #194 <https://www.github.com/FlexMeasures/flexmeasures/pull/194>`_]
* Monitored CLI tasks can get better names for identification [see `PR #193 <https://www.github.com/FlexMeasures/flexmeasures/pull/193>`_]
* Less custom logfile location, document logging for devs [see `PR #196 <https://www.github.com/FlexMeasures/flexmeasures/pull/196>`_]
* Keep forecasting and scheduling jobs in the queues for only up to one day [see `PR #198 <https://www.github.com/FlexMeasures/flexmeasures/pull/198>`_]


v0.6.1 | October 23, 2021
===========================

Bugfixes
-----------
* Fix (dev) CLI command for adding a ``GenericAssetType`` [see `PR #173 <https://www.github.com/FlexMeasures/flexmeasures/pull/173>`_]
* Fix (dev) CLI command for adding a ``Sensor`` [see `PR #176 <https://www.github.com/FlexMeasures/flexmeasures/pull/176>`_]
* Fix missing conversion of data source names and ids to ``DataSource`` objects [see `PR #178 <https://www.github.com/FlexMeasures/flexmeasures/pull/178>`_]
* Fix GetDeviceMessage to ensure chronological ordering of values [see `PR #216 <https://www.github.com/FlexMeasures/flexmeasures/pull/216>`_]


v0.6.0 | September 3, 2021
===========================

.. warning:: Upgrading to this version requires running ``flexmeasures db upgrade`` (you can create a backup first with ``flexmeasures db-ops dump``).
             In case you are using experimental developer features and have previously set up sensors, be sure to check out the upgrade instructions in `PR #157 <https://github.com/FlexMeasures/flexmeasures/pull/157>`_. Furthermore, if you want to create custom user/account relationships while upgrading (otherwise the upgrade script creates accounts based on email domains), check out the upgrade instructions in `PR #159 <https://github.com/FlexMeasures/flexmeasures/pull/159>`_. If you want to use both of these custom upgrade features, do the upgrade in two steps. First, as described in PR 157 and upgrading up to revision ``b6d49ed7cceb``, then as described in PR 159 for the rest.

.. warning:: The config setting ``FLEXMEASURES_LISTED_VIEWS`` has been renamed to ``FLEXMEASURES_MENU_LISTED_VIEWS``.

.. warning:: Plugins now need to set their version on their module rather than on their blueprint. See the `documentation for writing plugins <https://flexmeasures.readthedocs.io/v0.6.0/dev/plugins.html>`_.

New features
------------
* Multi-tenancy: Supporting multiple customers per FlexMeasures server, by introducing the ``Account`` concept, where accounts have users and assets associated [see `PR #159 <https://www.github.com/FlexMeasures/flexmeasures/pull/159>`_ and `PR #163 <https://www.github.com/FlexMeasures/flexmeasures/pull/163>`_]
* In the UI, the root view ("/"), the platform name and the visible menu items can now be more tightly controlled (per account roles of the current user) [see also `PR #163 <https://www.github.com/FlexMeasures/flexmeasures/pull/163>`_]
* Analytics view offers grouping of all assets by location [see `PR #148 <https://www.github.com/FlexMeasures/flexmeasures/pull/148>`_]
* Add (experimental) endpoint to post sensor data for any sensor. Also supports our ongoing integration with data internally represented using the `timely beliefs <https://github.com/SeitaBV/timely-beliefs>`_ lib [see `PR #147 <https://www.github.com/FlexMeasures/flexmeasures/pull/147>`_]

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/v060-multi-tenancy-error-monitoring/>`__.

Infrastructure / Support
------------------------
* Add possibility to send errors to Sentry [see `PR #143 <https://www.github.com/FlexMeasures/flexmeasures/pull/143>`_]
* Add CLI task to monitor if tasks ran successfully and recently enough [see `PR #146 <https://www.github.com/FlexMeasures/flexmeasures/pull/146>`_]
* Document how to use a custom favicon in plugins [see `PR #152 <https://www.github.com/FlexMeasures/flexmeasures/pull/152>`_]
* Allow plugins to register multiple Flask blueprints [see `PR #171 <https://www.github.com/FlexMeasures/flexmeasures/pull/171>`_]
* Continue experimental integration with `timely beliefs <https://github.com/SeitaBV/timely-beliefs>`_ lib: link multiple sensors to a single asset [see `PR #157 <https://github.com/FlexMeasures/flexmeasures/pull/157>`_]
* The experimental parts of the data model can now be visualised, as well, via ``make show-data-model`` (add the ``--dev`` option in ``Makefile``) [also in `PR #157 <https://github.com/FlexMeasures/flexmeasures/pull/157>`_]


v0.5.0 | June 7, 2021
===========================

.. warning:: If you retrieve weather forecasts through FlexMeasures: we had to switch to OpenWeatherMap, as Dark Sky is closing. This requires an update to config variables ― the new setting is called ``OPENWEATHERMAP_API_KEY``.

New features
------------
* Allow plugins to overwrite UI routes and customise the teaser on the login form [see `PR #106 <https://www.github.com/FlexMeasures/flexmeasures/pull/106>`_]
* Allow plugins to customise the copyright notice and credits in the UI footer [see `PR #123 <https://www.github.com/FlexMeasures/flexmeasures/pull/123>`_]
* Display loaded plugins in footer and support plugin versioning [see `PR #139 <https://www.github.com/FlexMeasures/flexmeasures/pull/139>`_]

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/v050-openweathermap-plugin-customisation/>`__.

Bugfixes
-----------
* Fix last login date display in user list [see `PR #133 <https://www.github.com/FlexMeasures/flexmeasures/pull/133>`_]
* Choose better forecasting horizons when weather data is posted [see `PR #131 <https://www.github.com/FlexMeasures/flexmeasures/pull/131>`_]

Infrastructure / Support
------------------------
* Add tutorials on how to add and read data from FlexMeasures via its API [see `PR #130 <https://www.github.com/FlexMeasures/flexmeasures/pull/130>`_]
* For weather forecasts, switch from Dark Sky (closed from Aug 1, 2021) to OpenWeatherMap API [see `PR #113 <https://www.github.com/FlexMeasures/flexmeasures/pull/113>`_]
* Entity address improvements: add new id-based `fm1` scheme, better documentation and more validation support of entity addresses [see `PR #81 <https://www.github.com/FlexMeasures/flexmeasures/pull/81>`_]
* Re-use the database between automated tests, if possible. This shaves 2/3rd off of the time it takes for the FlexMeasures test suite to run [see `PR #115 <https://www.github.com/FlexMeasures/flexmeasures/pull/115>`_]
* Make assets use MW as their default unit and enforce that in CLI, as well (API already did) [see `PR #108 <https://www.github.com/FlexMeasures/flexmeasures/pull/108>`_]
* Let CLI package and plugins use Marshmallow Field definitions [see `PR #125 <https://www.github.com/FlexMeasures/flexmeasures/pull/125>`_]
* Add ``time_utils.get_recent_clock_time_window`` function [see `PR #135 <https://www.github.com/FlexMeasures/flexmeasures/pull/135>`_]


v0.4.1 | May 7, 2021
===========================

Bugfixes
-----------
* Fix regression when editing assets in the UI [see `PR #122 <https://www.github.com/FlexMeasures/flexmeasures/pull/122>`_]
* Fixed a regression that stopped asset, market and sensor selection from working [see `PR #117 <https://www.github.com/FlexMeasures/flexmeasures/pull/117>`_]
* Prevent logging out user when clearing the session [see `PR #112 <https://www.github.com/FlexMeasures/flexmeasures/pull/112>`_]
* Prevent user type data source to be created without setting a user [see `PR #111 <https://github.com/FlexMeasures/flexmeasures/pull/111>`_]


v0.4.0 | April 29, 2021
===========================

.. warning:: Upgrading to this version requires running ``flexmeasures db upgrade`` (you can create a backup first with ``flexmeasures db-ops dump``).

New features
------------
* Allow for views and CLI functions to come from plugins [see also `PR #91 <https://github.com/FlexMeasures/flexmeasures/pull/91>`_]
* Configure the UI menu with ``FLEXMEASURES_LISTED_VIEWS`` [see `PR #91 <https://github.com/FlexMeasures/flexmeasures/pull/91>`_]

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/v040-plugin-support/>`__.

Bugfixes
-----------
* Asset edit form displayed wrong error message. Also enabled the asset edit form to display the invalid user input back to the user [see `PR #93 <https://www.github.com/FlexMeasures/flexmeasures/pull/93>`_]

Infrastructure / Support
------------------------
* Upgraded dependencies, including Flask-Security-Too [see `PR #82 <https://www.github.com/FlexMeasures/flexmeasures/pull/82>`_]
* Improved documentation after user feedback [see `PR #97 <https://www.github.com/FlexMeasures/flexmeasures/pull/97>`_]
* Begin experimental integration with `timely beliefs <https://github.com/SeitaBV/timely-beliefs>`_ lib: ``Sensor`` data as ``TimedBelief`` objects [see `PR #79 <https://www.github.com/FlexMeasures/flexmeasures/pull/79>`_ and `PR #99 <https://github.com/FlexMeasures/flexmeasures/pull/99>`_]
* Add sensors with CLI command currently meant for developers only [see `PR #83 <https://github.com/FlexMeasures/flexmeasures/pull/83>`_]
* Add data (beliefs about sensor events) with CLI command currently meant for developers only [see `PR #85 <https://github.com/FlexMeasures/flexmeasures/pull/85>`_ and `PR #103 <https://github.com/FlexMeasures/flexmeasures/pull/103>`_]


v0.3.1 | April 9, 2021
===========================

Bugfixes
--------
* PostMeterData endpoint was broken in API v2.0 [see `PR #95 <https://www.github.com/FlexMeasures/flexmeasures/pull/95>`_]


v0.3.0 | April 2, 2021
===========================

New features
------------
* FlexMeasures can be installed with ``pip`` and its CLI commands can be run with ``flexmeasures`` [see `PR #54 <https://www.github.com/FlexMeasures/flexmeasures/pull/54>`_]
* Optionally setting recording time when posting data [see `PR #41 <https://www.github.com/FlexMeasures/flexmeasures/pull/41>`_]
* Add assets and weather sensors with CLI commands [see `PR #74 <https://github.com/FlexMeasures/flexmeasures/pull/74>`_]

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/v030-pip-install-cli-commands-belief-time-api/>`__.

Bugfixes
--------
* Show screenshots in documentation and add some missing content [see `PR #60 <https://www.github.com/FlexMeasures/flexmeasures/pull/60>`_]
* Documentation listed 2.0 API endpoints twice [see `PR #59 <https://www.github.com/FlexMeasures/flexmeasures/pull/59>`_]
* Better xrange and title if only schedules are plotted [see `PR #67 <https://www.github.com/FlexMeasures/flexmeasures/pull/67>`_]
* User page did not list number of assets correctly [see `PR #64 <https://www.github.com/FlexMeasures/flexmeasures/pull/64>`_]
* Missing *postPrognosis* endpoint for >1.0 API blueprints [part of `PR #41 <https://www.github.com/FlexMeasures/flexmeasures/pull/41>`_]

Infrastructure / Support
------------------------
* Added concept pages to documentation [see `PR #65 <https://www.github.com/FlexMeasures/flexmeasures/pull/65>`_]
* Dump and restore postgres database as CLI commands [see `PR #68 <https://github.com/FlexMeasures/flexmeasures/pull/68>`_]
* Improved installation tutorial as part of [`PR #54 <https://www.github.com/FlexMeasures/flexmeasures/pull/54>`_]
* Moved developer docs from Readmes into the main documentation [see `PR #73 <https://github.com/FlexMeasures/flexmeasures/pull/73>`_]
* Ensured unique sensor ids for all sensors [see `PR #70 <https://github.com/FlexMeasures/flexmeasures/pull/70>`_ and (fix) `PR #77 <https://github.com/FlexMeasures/flexmeasures/pull/77>`_]


v0.2.3 | February 27, 2021
===========================

New features
------------
* Power charts available via the API [see `PR #39 <https://www.github.com/FlexMeasures/flexmeasures/pull/39>`_]
* User management via the API [see `PR #25 <https://www.github.com/FlexMeasures/flexmeasures/pull/25>`_]
* Better visibility of asset icons on maps [see `PR #30 <https://www.github.com/FlexMeasures/flexmeasures/pull/30>`_]

.. note:: Read more on these features on `the FlexMeasures blog <https://flexmeasures.io/v023-user-api-power-chart-api-better-icons/>`__.

Bugfixes
--------
* Fix maps on new asset page (update MapBox lib) [see `PR #27 <https://www.github.com/FlexMeasures/flexmeasures/pull/27>`_]
* Some asset links were broken [see `PR #20 <https://www.github.com/FlexMeasures/flexmeasures/pull/20>`_]
* Password reset link on account page was broken [see `PR #23 <https://www.github.com/FlexMeasures/flexmeasures/pull/23>`_]

Infrastructure / Support
------------------------
* CI via Github Actions [see `PR #1 <https://www.github.com/FlexMeasures/flexmeasures/pull/1>`_]
* Integration with `timely beliefs <https://github.com/SeitaBV/timely-beliefs>`__ lib: Sensors [see `PR #13 <https://www.github.com/FlexMeasures/flexmeasures/pull/13>`_]
* Apache 2.0 license [see `PR #16 <https://www.github.com/FlexMeasures/flexmeasures/pull/16>`_]
* Load js & css from CDN [see `PR #21 <https://www.github.com/FlexMeasures/flexmeasures/pull/21>`_]
* Start using marshmallow for input validation, also introducing ``HTTP status 422 (Unprocessable Entity)`` in the API [see `PR #25 <https://www.github.com/FlexMeasures/flexmeasures/pull/25>`_]
* Replace ``solarpy`` with ``pvlib`` (due to license conflict) [see `PR #16 <https://www.github.com/FlexMeasures/flexmeasures/pull/16>`_]
* Stop supporting the creation of new users on asset creation (to reduce complexity) [see `PR #36 <https://www.github.com/FlexMeasures/flexmeasures/pull/36>`_]
