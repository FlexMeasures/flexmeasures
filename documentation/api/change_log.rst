.. _api_change_log:

API change log
===============

.. note:: The FlexMeasures API follows its own versioning scheme. This is also reflected in the URL (e.g. `/api/v3_0`), allowing developers to upgrade at their own pace.

v3.0-45 | January xx, 2027
""""""""""""""""""""""""""""

- The ``event_resolution`` of a sensor tells calendar units from time: ``P1D`` is a calendar day in the timezone of the sensor, which can last 23 or 25 hours, and ``PT24H`` is always 24 hours. ``POST`` and ``PATCH`` accept either one, and also weeks, months, quarters and whole years (``P1M``, ``P3M`` or ``P1Y``, but not ``P2M``), but no mix of calendar units and time (such as ``P1DT12H``), and responses return what was set. Sensors created earlier with ``PT24H`` were stored as daily sensors, and now return ``P1D`` [see `PR #3125 <https://www.github.com/FlexMeasures/flexmeasures/pull/3125>`_].
- ``PATCH /api/v3_0/sensors/<id>`` refuses a new ``timezone`` with a 422 if the sensor records per day, month or year and already has data. Such data starts at midnight in the current timezone, so it would no longer be found when asking for days in the new one [see `PR #3125 <https://www.github.com/FlexMeasures/flexmeasures/pull/3125>`_].
- ``POST /api/v3_0/sensors/<id>/data`` for a sensor that records per day (or month or year) divides a ``duration`` in calendar units on the calendar, so three values over ``P3D`` are daily values, also if the clock changes. A ``duration`` in time is accepted if it is exactly how long those days take, such as ``PT71H`` for three days of which one has 23 hours, and is refused with a 422 otherwise. For sensors that record per month or year, the ``duration`` may be in months or years [see `PR #3125 <https://www.github.com/FlexMeasures/flexmeasures/pull/3125>`_].
- ``GET /api/v3_0/sensors/<id>/data`` returns the ``resolution`` of daily data as ``P1D`` rather than ``PT24H``, and takes a requested ``resolution`` in either form. For a sensor that records per day (or month or year), a ``duration`` in calendar units is counted on the calendar of the sensor, so data can be read back with the ``start`` and ``duration`` it was posted with. A ``duration`` in months or years is no longer returned as ``PT0H`` [see `PR #3125 <https://www.github.com/FlexMeasures/flexmeasures/pull/3125>`_].
- ``POST /api/v3_0/sensors/<id>/schedules/trigger`` refuses a ``resolution`` in calendar units (such as ``P1D``), as a schedule consists of steps of equal length; use ``PT24H`` instead. A ``resolution`` that does not fit the resolution of the sensor is refused with a 422, too, rather than failing with a 500. Without a ``resolution``, a schedule for a daily sensor is computed per hour. Triggering a schedule that would be saved on a sensor that records per month or year is refused with a 422 [see `PR #3125 <https://www.github.com/FlexMeasures/flexmeasures/pull/3125>`_].
- The sensor details in chart data (such as ``GET /api/v3_0/assets/<id>/chart_data``) have a new field ``calendar`` for sensors that record in calendar units, with the ``months`` and ``days`` that each event lasts and the ``timezone`` to count them in; for these sensors, ``event_resolution`` is an average in seconds [see `PR #3125 <https://www.github.com/FlexMeasures/flexmeasures/pull/3125>`_].
- ``DELETE /api/v3_0/sensors/<id>/data`` and ``GET /api/v3_0/sensors/<id>/stats`` find the end of a day on the calendar of the sensor [see `PR #3125 <https://www.github.com/FlexMeasures/flexmeasures/pull/3125>`_].
- ``POST /api/v3_0/sensors/<id>/data`` with values at a finer resolution than the sensor's, which are summed (as for ``cell-method: sum``), no longer records 0 for an event for which all posted values are ``null``: nothing is recorded for it, as was already the case for values that are averaged. The same goes for empty cells in a file sent to ``POST /api/v3_0/sensors/<id>/data/upload``; a file without any rows for such an event no longer fails with a 500 [see `PR #3146 <https://www.github.com/FlexMeasures/flexmeasures/pull/3146>`_].
- ``POST /api/v3_0/sensors`` and ``PATCH /api/v3_0/sensors/<id>`` refuse the sensor attribute ``cell-method: point`` with a 422 if the sensor's ``event_resolution`` is not zero (``PT0M``), as an instant has no duration. ``PATCH`` accepts it on a sensor that already combines the two, unless its ``cell-method`` or ``event_resolution`` changes. An unknown value for ``interpolate`` is refused with a 422 that lists the known ones, rather than failing with a 500 [see `PR #3144 <https://www.github.com/FlexMeasures/flexmeasures/pull/3144>`_].
- ``POST /api/v3_0/sensors``, ``POST /api/v3_0/assets/<id>/schedules/trigger`` and ``POST /api/v3_0/sensors/<id>/forecasts/trigger`` refuse a request body that is not a JSON object (such as ``null``, or an array) with a 422 that says so, and ``POST /api/v3_0/sensors/<id>/data/upload`` does so for a request without a file, rather than failing with a 500 [see `PR #3162 <https://www.github.com/FlexMeasures/flexmeasures/pull/3162>`_].
- ``DELETE /api/v3_0/sensors/<id>/data`` and ``DELETE /api/v3_0/sensors/<id>/annotations`` refuse a request body that they cannot read as filters, with a 400 if it is broken JSON, and with a 422 if it is not a JSON object or is sent without ``Content-Type: application/json``. They also refuse query parameters in the URL (such as ``?start=...``) with a 422, as filters belong in the request body. They used to ignore all of these, and so delete everything. Without any filters (no request body, or ``{}``), they still delete everything [see `PR #3162 <https://www.github.com/FlexMeasures/flexmeasures/pull/3162>`_].
- ``GET /api/v3_0/sensors/<id>/status`` now also returns the kebab-case fields ``staleness-since``, ``source-type``, ``asset-id`` and ``asset-name``, alongside the existing snake_case fields, which are deprecated: they keep their values for now and will be removed in a future API version. New clients should read the kebab-case fields [see `PR #2773 <https://www.github.com/FlexMeasures/flexmeasures/pull/2773>`_].

v3.0-44 | January xx, 2027
""""""""""""""""""""""""""""

- ``POST /api/v3_0/sensors/<id>/data`` accepts an optional ``source-type``, to record the data under a data source of that type: ``user`` (the default, as before) or ``forecaster``. Other types are refused with a 422 that names the accepted ones. The data source is the posting user's own whatever its type, with the user's ID and organisation, and each type is a separate data source of that user, so ``GET /api/v3_0/sensors/<id>/data`` with ``source-type=forecaster`` returns what a user posted as ``forecaster``, and not what they posted as ``user`` [see `PR #3083 <https://www.github.com/FlexMeasures/flexmeasures/pull/3083>`_].
- The ``operation-modes`` of a flex-model, as accepted by ``POST /api/v3_0/assets/<id>/schedules/trigger`` and ``POST /api/v3_0/sensors/<id>/schedules/trigger``, each take an optional ``charging-efficiency`` (with a ``consumption-range``) and ``discharging-efficiency`` (with a ``production-range``), in the formats of the flex-model fields of the same name, which they replace while the device runs in that mode [see `PR #3101 <https://www.github.com/FlexMeasures/flexmeasures/pull/3101>`_].
- The ``scheduler_info`` in the response of ``GET /api/v3_0/sensors/<id>/schedules/<uuid>`` has a new field ``stock-values``, if the scheduler gave a value to the energy left in storage at the end of the schedule: per storage that the user may read, its ``asset``, its ``state-of-charge`` sensor (or ``null``), and in ``values`` what a kWh is worth in each range of fill levels, such as ``{"from": "0 kWh", "to": "4 kWh", "value": "0.297 EUR/kWh"}`` [see `PR #3108 <https://www.github.com/FlexMeasures/flexmeasures/pull/3108>`_].
- The ``group`` field of a flex-model entry also takes a list of groups, and a ``share`` per group: the share of the device's power that counts towards the group, as a fraction (``"1/3"``), a percentage (``"50%"``) or a number (``0.5``), by default 100%. This holds for ``POST /api/v3_0/assets/<id>/schedules/trigger``, and for the flex-model stored on an asset (``POST /api/v3_0/assets`` and ``PATCH /api/v3_0/assets/<id>``). A single group without a share works as before [see `PR #3103 <https://www.github.com/FlexMeasures/flexmeasures/pull/3103>`_].
- ``GET /api/v3_0/sensors/<id>/schedules/<uuid>``: in the ``groups`` of a reaction object, a member of which only a share of its power counts towards the group comes with that ``share``, such as ``{"sensor": 15, "share": 0.5}``. Members that count in full are served as before, without a ``share``. A client that applies the reaction rules of devices with shares has to read it. If the ``FlexMeasures-Client-Version`` header names a version of the FlexMeasures Client that does not (before v0.12.0), a device with a ``share`` in its groups gets a flat ``curve`` at its scheduled value instead, without ``groups`` [see `PR #3103 <https://www.github.com/FlexMeasures/flexmeasures/pull/3103>`_].
- ``POST /api/v3_0/sensors/<id>/data/upload`` refuses a file it cannot read with a 422 that names the file and the reason (under ``uploaded-files``, by the position of the file), rather than failing with a 500. ``POST /api/v3_0/sensors/<id>/data`` does the same for data that turns out invalid only when it is processed (meter data in the future, or a prognosis of the past). With a worker on the ingestion queue, the request is still accepted first, and the status of the job gives the reason [see `PR #3122 <https://www.github.com/FlexMeasures/flexmeasures/pull/3122>`_].

v3.0-43 | January xx, 2027
""""""""""""""""""""""""""""

- ``POST /api/v3_0/sensors/<id>/data`` refuses an empty or missing ``values`` list, and a request body that is not a JSON object (such as an array), with a 422 that says what to send, rather than failing with a 500 [see `PR #3073 <https://www.github.com/FlexMeasures/flexmeasures/pull/3073>`_].

v3.0-42 | January xx, 2027
""""""""""""""""""""""""""""

- ``POST /api/v3_0/assets``, ``PATCH /api/v3_0/assets/<id>``, ``POST /api/v3_0/sensors``, ``PATCH /api/v3_0/sensors/<id>`` and ``PATCH /api/v3_0/accounts/<id>`` refuse ``attributes`` that are not a JSON object (such as a list or a number, also when sent as a JSON string) with a 422, rather than failing with a 500. ``PATCH /api/v3_0/assets/<id>`` also answers a 422 to a body that is not a JSON object [see `PR #3072 <https://www.github.com/FlexMeasures/flexmeasures/pull/3072>`_].

v3.0-41 | January xx, 2027
""""""""""""""""""""""""""""

- ``GET /api/v3_0/users`` accepts ``id`` as ``sort-by``, and lists users without a last login (or last seen) time last when sorting by it, in either direction. ``GET /api/v3_0/accounts`` sorted by ``assets`` or ``users`` follows that number alone, where each count used to be multiplied by the other. Both endpoints break ties by ID, so pages neither repeat nor skip records.
- ``GET /api/v3_0/users``, ``GET /api/v3_0/users/<id>`` and the audit logs of users, accounts and assets (``GET /api/v3_0/users/<id>/auditlog``, ``GET /api/v3_0/accounts/<id>/auditlog`` and ``GET /api/v3_0/assets/<id>/auditlog``) return ``last_login_at``, ``last_seen_at`` and ``event_datetime`` timezone-aware, in the timezone of the requesting user, where they used to be naive (in UTC). For ``GET /api/v3_0/accounts/<id>/auditlog`` this also changes the format of ``event_datetime``, from an HTTP date (``Sun, 13 Dec 2026 12:00:00 GMT``) to ISO 8601 (``2026-12-13T13:00:00+01:00``), as the other endpoints already used. [see `PR #3028 <https://www.github.com/FlexMeasures/flexmeasures/pull/3028>`_]

v3.0-40 | January xx, 2027
""""""""""""""""""""""""""""

**Assets and sensors**

- ``GET /api/v3_0/assets/<id>`` and ``GET /api/v3_0/sensors/<id>`` send an ``ETag`` header, which changes when the asset or sensor changes (anything that ``GET`` returns, its attributes included); ``PATCH`` on them sends the new one.
- ``PATCH /api/v3_0/assets/<id>`` and ``PATCH /api/v3_0/sensors/<id>`` honour ``If-Match``: with an ETag that no longer matches the stored asset or sensor, the update is refused with ``412`` (``PRECONDITION_FAILED``), so a client does not overwrite what another client changed meanwhile. It can then read the asset or sensor again and retry. The ETag's weak form (``W/"…"``), which a proxy that compresses responses may send on, matches as well. Without ``If-Match`` (or with ``*``), ``PATCH`` works as before. [see `PR #3053 <https://www.github.com/FlexMeasures/flexmeasures/pull/3053>`_]
- ``GET`` and ``PATCH`` of ``/api/v3_0/assets/<id>`` and ``/api/v3_0/sensors/<id>`` take an optional query parameter ``namespace``, a top-level key of the attributes (e.g. ``?namespace=s2``). ``GET`` then returns only that namespace's contents (``{}`` if it does not exist yet), with an ETag of those contents. ``PATCH`` then takes the namespace's new contents as its body and replaces only that namespace, leaving other namespaces and fields untouched; ``If-Match`` is compared with the namespace's ETag, so a change to another namespace does not make it stale, and the response is the namespace's new contents with their new ETag. An empty namespace is refused with ``422``. [see `PR #3053 <https://www.github.com/FlexMeasures/flexmeasures/pull/3053>`_]

v3.0-39 | January xx, 2027
""""""""""""""""""""""""""""

- ``POST /api/v3_0/assets/<id>/schedules/trigger``: when a device in the (passed or stored) flex-model has ``react`` set, a nowcast job, queued on the scheduling queue and awaited by the scheduling job, first records a nowcast on each inflexible device in the flex-context whose asset lies in the scheduled asset's tree (itself, its ancestors and descendants) and belongs to the same organisation, under a data source of type ``forecaster`` and model ``PersistenceNowcaster``, and the schedule reads it, also through sensor references with source filters. The response then lists the sensors to be nowcast (with the nowcast job) or why not under ``forecast-refresh``, and the scheduling job's result reports per sensor, under ``forecast-refresh``, whether a nowcast was recorded, or why not, also if the nowcast job failed, in which case the schedule is computed on the forecasts on record. Such a trigger always creates a new scheduling job [see `PR #2960 <https://www.github.com/FlexMeasures/flexmeasures/pull/2960>`_].

v3.0-38 (FlexMeasures v1.2.2) | January xx, 2027
""""""""""""""""""""""""""""""""""""""""""""""""

- ``GET /api/v3_0/sensors/<id>/schedules/<uuid>``: the reaction objects no longer hold ``react`` and ``band``, which were served for clients of the v1.2.0 release candidates and due for removal before v1.2.0; each holds ``reference`` and ``curve`` (and ``groups``, where the device belongs to any). Reaction rules stored without a curve (as by a scheduling job of such a release candidate) are answered with a ``400 UNKNOWN_SCHEDULE`` [see `PR #3097 <https://www.github.com/FlexMeasures/flexmeasures/pull/3097>`_].
- ``GET /api/v3_0/jobs/<uuid>`` and ``GET /api/v3_0/sensors/<id>/schedules/<uuid>`` answer a deferred job with its ``DEFERRED`` status and the status and id of the job it waits for, rather than failing with a 500. ``GET /api/v3_0/sensors/<id>/schedules/<uuid>`` serves the sensor's schedule for the job id that ``POST /api/v3_0/assets/<id>/schedules/trigger`` returns for a sequential schedule, as documented, rather than failing with a 500; it answers ``UNKNOWN_SCHEDULE`` once the chain's device jobs have expired [see `PR #3074 <https://www.github.com/FlexMeasures/flexmeasures/pull/3074>`_].

v3.0-38 | December 18, 2026
""""""""""""""""""""""""""""

**Authentication**

- ``POST /api/requestAuthToken`` accepts ``include-refresh-token`` to return a rotating refresh token and the access token's remaining lifetime in seconds. Use ``POST /api/refreshAuthToken`` to rotate the refresh token and issue a new access token (a client that lost the response can retry once with the same refresh token within a grace period, 60 seconds by default, and gets the same replacement refresh token), and ``POST /api/revokeRefreshToken`` to revoke its family. An opt-in request returns ``409`` with ``refresh_token_family_limit`` when the user's active API refresh-token families reach the configured limit. See :ref:`api_refresh_tokens`.

**Organisations**

- Consultants can now also access their clients' clients, at any depth in the consultancy chain: ``GET /api/v3_0/accounts`` lists them, and the account, asset, sensor, user and audit-log endpoints authorize against the whole chain, as do switching an automation's ``monitored`` and choosing its ``run-as`` user (``POST /api/v3_0/assets/<id>/automations`` and ``PATCH /api/v3_0/assets/<id>/automations/<automation_id>``). ``POST /api/v3_0/accounts`` lets a non-admin set ``consultancy-account-id`` to one of their client accounts (at any depth) that has the Consultancy account role, and ``PATCH /api/v3_0/accounts/<id>`` answers ``422`` for a ``consultancy-account-id`` that would create a cycle in the chain. Both endpoints now take the consultancy account as ``consultancy-account-id``; ``consultancy_account_id`` remains accepted. A change of an account's consultancy is now also recorded in the audit logs of its old and new consultancy accounts. [see `PR #2974 <https://www.github.com/FlexMeasures/flexmeasures/pull/2974>`_]

**Sensor data**

- ``POST /api/v3_0/sensors/<id>/data`` accepts ``repeat`` (``daily``, ``same-weekday``, ``workdays`` or ``weekends``) and ``until`` (an inclusive local date), to save the posted values and repeat them on the same local time until that date; the response then includes a ``report`` on what daylight saving time transitions did to the repeats. It also accepts ``dry-run``, to get the values that would be saved (as ``data``, in the sensor's unit and at its resolution) without saving them, answered directly rather than as a job.
- ``POST /api/v3_0/sensors/<id>/data`` refuses a calendar ``duration`` (such as ``P1M``) with a 422, rather than failing with a 500.
- ``POST /api/v3_0/sensors`` and ``PATCH /api/v3_0/sensors/<id>`` validate the sensor attribute ``cell-method`` (``sum``, ``mean``, ``maximum``, ``minimum`` or ``point``), and refuse misspellings of its name such as ``cell_method``. ``POST /api/v3_0/sensors/data`` resamples by ``cell-method`` in any unit: ``sum`` is split and summed, ``mean`` repeated and averaged, ``maximum`` and ``minimum`` repeated and aggregated by maximum or minimum, and ``point`` repeated, keeping the last value per interval.
- ``POST /api/v3_0/sensors/data`` records values posted at another resolution than the sensor's in the right amounts, depending on the sensor attribute ``cell-method`` (following the CF conventions' cell methods):

  - ``sum``, for a change over the interval (such as a meter's consumption per quarter-hour in kWh): values in an energy unit are split when posted at a coarser resolution (4 kWh in an hour is 1 kWh in each quarter-hour) and summed when posted at a finer one (1 kWh in each quarter-hour is 4 kWh in the hour);
  - ``mean`` (the default), for levels (such as state-of-charge targets in kWh), flows (such as kW) and prices: values are repeated and averaged, as before;
  - ``maximum``, ``minimum`` and ``point`` are recognised, and resampled like ``mean`` for now;
  - values in a power unit posted to a sensor in an energy unit are converted over the posted resolution and then split or summed (4 kW per quarter-hour to an hourly kWh sensor is 4 kWh), unless the sensor's ``cell-method`` is not ``sum``, in which case they are refused with ``422``;
  - values in kWh posted to a kW sensor at a coarser resolution are converted over the posted resolution before they are repeated (4 kWh in an hour is 4 kW in each quarter-hour, not 16 kW);
  - values posted with a ``horizon`` at a finer resolution are aggregated into one value per sensor interval (summing them raised an error, and averaging them left them unaggregated);
  - an unknown ``cell-method`` on the sensor is refused with ``422``, naming the attribute and its allowed values.
- ``GET /api/v3_0/sources`` accepts ``model``, to list only the sources of one model, such as the data generator class of a plugin automation type, as several plugin types can record under the same source ``type``.

**Assets and charts**

- ``GET /api/v3_0/assets/<id>/chart`` now takes the public names of the asset chart types as ``chart-type``: ``default`` (the default) and ``charge-point-sessions``. The values it took so far, ``chart_for_multiple_sensors`` and ``chart_for_chargepoint_sessions``, are still accepted, as legacy values for ``default`` and ``charge-point-sessions``, respectively.
- ``GET /api/v3_0/assets/<id>/chart_data`` now accepts ``chart-type``, as ``GET /api/v3_0/assets/<id>/chart`` does, with the same values, and then returns only the data that chart type draws. For ``default``, that leaves out the sensors which appear only in a graph titled "Charge Point sessions"; for ``charge-point-sessions``, it is the charging-session sensors, ``charge points power`` from "Power flow by type", and the "Prices" sensors. An unknown ``chart-type`` gets a ``422``. Without ``chart-type``, or with an empty one, it returns the data of every sensor in the asset's ``sensors_to_show``, as before.
- ``GET /api/v3_0/assets/<id>/chart`` with ``include-data`` now likewise inlines only the data of the sensors the chosen chart type draws, where it used to inline the data of every sensor in the asset's ``sensors_to_show``. Without ``chart-type``, that is the ``default`` chart type.
- An asset's ``sensors_to_show`` can be ``null``, which is now the default for a new asset: its graphs are then suggested (two of its sensors). ``POST /api/v3_0/assets`` and ``PATCH /api/v3_0/assets/<id>`` accept ``null`` to reset it to suggested graphs, while an empty list (``[]``) means no graphs. Assets whose ``sensors_to_show`` was an empty list now have ``null``, so ``GET /api/v3_0/assets/<id>`` returns ``"null"`` for them, rather than ``"[]"``.
- ``GET /api/v3_0/assets/<id>/kpis`` adds ``has_missing_kpi_days`` to its response, saying whether a daily KPI has no usable result for one or more calendar days in the requested range [see `PR #2824 <https://www.github.com/FlexMeasures/flexmeasures/pull/2824>`_].

**Scheduling**

- Added the ``priorities`` field to the flex-context and the ``priority`` field to the storage flex-model (see :ref:`flex_context` and :ref:`flex_models_and_schedulers`). A device naming a priority gets its state-of-charge constraints priced with the ``soc-minima-breach-price`` and ``soc-maxima-breach-price`` set for that priority, falling back to those of the context listing it. In a multi-commodity flex-context, each commodity context lists its own ``priorities``. Naming a priority that the context of the device's commodity does not list is rejected.
- Fixed: when a sequential schedule (triggered with ``"sequential": true`` on `/assets/(id)/schedules/trigger <../api/v3_0.html#post--api-v3_0-assets-id-schedules-trigger>`_ (POST)) cannot schedule one of its devices, and the scheduler defines no fallback scheduler, the job whose id was returned now reaches a terminal failed state, rather than staying deferred indefinitely. ``GET /api/v3_0/jobs/<uuid>`` answers such a job with ``422 Unprocessable Entity``, a ``FAILED`` status and a ``message`` naming the device that could not be scheduled, the devices that were consequently not scheduled either, and the devices that were scheduled before it; ``GET /sensors/<id>/schedules/<uuid>`` answers with ``UNKNOWN_SCHEDULE`` and the same reason.
- In a flex-context with commodity contexts (see :ref:`flex_context`), each commodity context now relaxes the constraints of its own devices and site, at its own breach prices (including ``soc-delta-breach-price``) or the default ones, following its own relax flags. Breach prices and relax flags at the top level no longer apply to devices of other commodities than electricity. A device whose commodity has no context relaxes its constraints as a commodity context does by default.
- Fields at the top level of a flex-context, including the one stored on the asset, now count for a listed electricity context, rather than being ignored. A top-level consumption price without a production price keeps serving as the production price there, while a deprecated ``consumption-price-sensor`` or ``production-price-sensor`` there is rejected (``422``), naming its replacement.
- A flex-context passed as a list now overrides the fields stored on the asset, like a flex-context passed as a dict does, rather than the other way round.

**Jobs**

- ``GET /api/v3_0/assets/<id>/jobs`` accepts ``queue``, to list only the jobs of one queue: ``forecasting``, ``scheduling`` or ``reporting``. On a paginated response, ``num-records`` still counts all jobs, and ``filtered-records`` counts the jobs of that queue.
- Added ``POST /api/v3_0/jobs/<uuid>/rerun``, to queue a failed forecasting, scheduling or reporting job again under the same UUID. It needs the permission to trigger that kind of job, counts against the trigger rate limit, and returns ``409`` for a job that has not failed. ``GET /api/v3_0/assets/<id>/jobs`` reports for each job whether you may re-run it, in ``can_rerun``.

**Reporting**

- The input of a report, in ``POST /api/v3_0/assets/<id>/reports/trigger`` and in the parameters of a report automation, takes its multiword fields in kebab-case, such as ``source-types`` and ``most-recent-beliefs-only``, and calls ``belief_time`` ``prior`` and ``source_account_ids`` ``source-account``. The snake_case spelling (``source_types``) is still accepted for the fields the input had up to v1.1, and an input giving a field in both spellings is refused with ``422``, naming both.
- The other multiword fields of a report's parameters (``check-output-resolution``, ``belief-horizon`` and the ``PandasReporter``'s ``use-latest-version-only``), and of the configs of the ``PandasReporter`` (``required-input``, ``required-output``, and ``df-input``, ``df-output`` and ``skip-if-empty`` in its transformations) and the ``ProfitOrLossReporter`` (``loss-is-positive``), are spelled in kebab-case too, in ``POST /api/v3_0/assets/<id>/reports/trigger`` and in report automations, and ``GET /api/v3_0/report-templates`` spells them so. The snake_case spelling is still accepted, and a field given in both spellings is refused with ``422``, naming both. The prices in the config of the ``ProfitOrLossReporter`` are now called ``consumption-price`` and ``production-price``, as in the flex-context, and take a sensor reference, such as ``{"sensor": 1}``, which can filter the prices by source with ``source-types``, ``exclude-source-types``, ``sources`` and ``source-account`` (any other key is refused with ``422``); ``consumption_price_sensor`` and ``production_price_sensor`` (also spelled with hyphens) and a bare sensor ID are still accepted, and the ``energy-costs`` template has its price placeholder at ``consumption-price.sensor``. An ``AggregatorReporter`` input setting a search criterion the reporter sets itself (``event-starts-after``, ``event-ends-before``, ``prior``, ``horizons-at-most`` or ``one-deterministic-belief-per-event``) is refused with ``422``.
- Added ``GET /api/v3_0/report-templates`` and ``GET /api/v3_0/report-templates/<name>``, to list the prepared report templates or get one, each with its reporter, config and parameters, and a description of each ``FILL_IN`` placeholder it leaves open;
  a sensor placeholder says which sensors fit it, by the ``unit`` their unit converts to, the ``dimension`` of their unit, or whether it shares its unit with others (``same-unit`` or ``compatible-units``).
- ``POST /api/v3_0/assets/<id>/automations`` refuses a reporting automation with a ``FILL_IN`` template placeholder left in its config or parameters, with ``422``, naming each one.
- ``GET /api/v3_0/sources`` accepts ``data-generator``, listing only the sources whose data generator is of the named class or a subclass of it, matched case-insensitively, whatever their type: ``data-generator=AggregatorReporter`` lists the sums, also those saved as forecasts, and ``data-generator=Reporter`` every report. A name that is neither an installed data generator nor the model of a source the user can list, such as a typo, is refused with a ``422``.

**Automations**

- ``POST /api/v3_0/assets/<id>/automations`` and ``PATCH /api/v3_0/assets/<id>/automations/<automation-id>`` accept ``depends-on``, a list like ``[{"automation": 7, "allow-failure": false}]``, to have an automation's runs wait for the latest runs of other automations due at or before their own scheduled time, and automation responses report it, each upstream automation the caller may read coming with its ``name``, ``asset`` and ``asset-name``.
- ``POST /api/v3_0/assets/<id>/automations/<automation-id>/trigger`` records the run it starts, as a run on demand, so it shows in the automation's run history.
- ``POST /api/v3_0/assets/<id>/automations/<automation-id>/trigger`` accepts ``with-upstream=true``, to first run the active automations this one waits for, or ``with-downstream=true``, to also run the active automations that wait for this one, in chain order, and ``exclude`` to exclude some of them; the response lists the runs under ``runs`` and the automations that do not run under ``excluded``, each with the reason.
- Added ``GET /api/v3_0/assets/<id>/automations/<automation-id>/run-plan?include=upstream|downstream``, to see what running an automation along with what is upstream or downstream of it comes down to.
- Added ``GET /api/v3_0/assets/automations``, to list the automations on public assets (``scope=public``) or every automation the caller may read (``scope=all``), all at once, or one page at a time with ``page`` and ``per-page``.
- ``GET /api/v3_0/assets/<id>/automations/<automation-id>?include=waited-for-by`` reports ``waited-for-by``, the automations that wait for this one, each with its ``name``, ``asset`` and ``asset-name`` if you may read it.
- `PATCH /assets/(id)/automations/(id) <../api/v3_0.html#patch--api-v3_0-assets-id-automations-automation-id>`_ also takes ``parameters``, ``data-generator``, ``config`` and ``source``, checked as on creation, against the access of both the user making the change and the user the automation runs as; ``run-as-me`` makes the user making the change the one it runs as instead. A refusal for the user it runs as carries ``reason: run-user-inactive`` or ``reason: run-user-lacks-access``, as the automation's ``status`` does, and so does such a refusal of a run on demand. Admins, the account admins of the asset's organisation and its consultants can send ``run-as`` with a user ID to have the automation run as that user, which is refused when that user could not run it, with ``reason: named-run-user-lacks-access``.
- `POST /assets/(id)/automations/(id)/trigger <../api/v3_0.html#post--api-v3_0-assets-id-automations-automation-id-trigger>`_ answers ``403`` with the same ``reason`` and ``refusal`` when the user the automation runs as may not run it.
- ``POST /api/v3_0/assets/<id>/automations`` and ``PATCH /api/v3_0/assets/<id>/automations/<automation-id>`` accept ``max-job-retries``, ``job-retry-delay``, ``max-dispatch-attempts`` and ``dispatch-retry-delay`` (for a plugin's type, the first two are refused with ``422`` unless the plugin declares its jobs safe to retry, and the last two unless it declares its runs safe to queue again), and automation responses include them; in a PATCH, ``null`` restores a setting's default. Each job in a run's details reports its ``retry-count`` and, while it waits for a retry, its ``retry-due-at``.
- A run's entry in ``run-stats`` adds ``direct-run-of``: for a run that records a direct run of a job of another run (see ``flexmeasures jobs run-job --direct-run``), that run and job, as ``{"run": <run-id>, "job": <job-id>}``, and null for any other run.
- Automation responses include ``runs-as``, the user whose access every run checks (null for an automation set up through the CLI).
- Automation responses include ``status``, saying whether the automation's runs can start and work: ``{"state": "ok"}``, ``{"state": "runs-refused"}`` with a ``reason`` (``run-user-inactive``, ``run-user-lacks-access``, ``plugin-unavailable`` or ``definition-invalid``) and a ``message``, ``{"state": "runs-failing"}`` with the reason ``jobs-failed`` when the jobs of the latest run failed, or ``{"state": "unknown"}`` until first checked; ``since`` says when it last changed.
- `GET /assets/(id)/automations/(id) <../api/v3_0.html#get--api-v3_0-assets-id-automations-automation-id>`_ answers anyone who may read the asset, also where the automation involves a sensor they may not read; such a sensor is listed with its ID only, with ``readable`` false.

**Annotations**

- ``POST /api/v3_0/accounts/<id>/annotations``, ``POST /api/v3_0/assets/<id>/annotations`` and ``POST /api/v3_0/sensors/<id>/annotations`` change the ``end`` of an existing annotation (re-posted with the same ``prior``) only if the server sets ``FLEXMEASURES_ALLOW_DATA_OVERWRITE``, and answer ``409`` otherwise. The new end shows everywhere the annotation is linked to, so it also needs permission to annotate every sensor, asset and account the annotation is linked to, or they answer ``403`` and change nothing. Both messages name where else the annotation is shown, as far as the user can read it. [see `PR #3042 <https://www.github.com/FlexMeasures/flexmeasures/pull/3042>`_]

v3.0-37 (FlexMeasures v1.1.6) | January xx, 2027
""""""""""""""""""""""""""""""""""""""""""""""""

- ``GET /api/v3_0/jobs/<uuid>`` and ``GET /api/v3_0/sensors/<id>/schedules/<uuid>`` answer a deferred job with its ``DEFERRED`` status and the status and id of the job it waits for, rather than failing with a 500. ``GET /api/v3_0/sensors/<id>/schedules/<uuid>`` serves the sensor's schedule for the job id that ``POST /api/v3_0/assets/<id>/schedules/trigger`` returns for a sequential schedule, as documented, rather than failing with a 500; it answers ``UNKNOWN_SCHEDULE`` once the chain's device jobs have expired [see `PR #3074 <https://www.github.com/FlexMeasures/flexmeasures/pull/3074>`_].

v3.0-37 (FlexMeasures v1.1.4) | December 14, 2026
"""""""""""""""""""""""""""""""""""""""""""""""""

- A storage flex-model without ``soc-min`` gets a lower bound of 0 again, as it did before FlexMeasures v1.0.0.

v3.0-37 | November 29, 2026
""""""""""""""""""""""""""""

- New flex-context field ``soc-delta-breach-price``: the price per unit of energy at which the scheduler may leave part of the forecast ``soc-usage`` or ``soc-gain`` unapplied, rather than fail when it would push the state of charge past ``soc-min`` or ``soc-max``. It defaults to 50000 EUR/kWh (in the flex-context's currency) when SoC constraints are relaxed, which they are by default; setting ``relax-soc-constraints`` (or ``relax-constraints``) to ``false`` applies the forecasts in full, as before.

v3.0-36 | November 23, 2026
""""""""""""""""""""""""""""

Security release (FlexMeasures v1.1.2); see the :ref:`changelog <v1.1.2-behaviour-changes>` for the advisories behind these changes. FlexMeasures v1.0.3 makes the same changes, except those to reports, automations and data sources, which v1.0 does not offer through the API.

**Authentication**

- ``POST /api/requestAuthToken`` answers an unknown email address with ``401``, like a wrong password, instead of ``404``. It also answers ``401`` to a deactivated user, to a request from a logged-in session that does not send the user's correct password, and, on servers with two-factor authentication (``SECURITY_TWO_FACTOR``), to an email address and password alone for a user who logs in with a second factor (unless the host sets ``FLEXMEASURES_ALLOW_PASSWORD_TOKENS_WITH_2FA``). Such a user can still request a token from a session that completed the second factor.
- After too many failed attempts for one email address (by default 10 in 15 minutes from one client address), ``POST /api/requestAuthToken`` answers ``429`` until the window ends, whether the password is right or not.
- An auth token in the URL query (``?auth_token=…``) is refused with ``400 (Bad Request)`` on every endpoint. Send it in the ``Authorization`` header.

**Requests and responses**

- Every request body is limited to the server's sensor data ingestion limit (3.1 MB by default), unless the host configures another limit; larger bodies get ``413 (Payload Too Large)``, also when sent without a ``Content-Length`` header.
- Every response carries ``X-Content-Type-Options: nosniff``, ``X-Frame-Options: SAMEORIGIN``, ``Content-Security-Policy: frame-ancestors 'self'`` and ``Referrer-Policy: strict-origin-when-cross-origin``, unless the host changes them.
- ``GET /api/v3_0/assets/<id>/chart``, ``GET /api/v3_0/assets/<id>/chart_data``, ``GET /api/v3_0/assets/<id>/chart_annotations`` and their sensor equivalents (under ``/api/ui/sensor`` and ``/api/dev/sensor``) answer with ``Content-Type: application/json`` instead of ``text/html``. The response body is unchanged.

**Assets, flex-configs and schedules**

- ``POST /api/v3_0/assets`` and ``PATCH /api/v3_0/assets/<id>`` refuse (``403``) a ``flex_context`` or ``flex_model`` that names a sensor the user may not read, or an output sensor (such as ``consumption``, ``production``, ``state-of-charge``, ``aggregate-power`` or a group) on which the user may not record data. On ``PATCH``, only references that are new, or moved to another field, are checked.
- ``POST /api/v3_0/sensors/<id>/schedules/trigger`` and ``POST /api/v3_0/assets/<id>/schedules/trigger`` require the right to record data on every output sensor named in the request (``403`` otherwise), so users other than admins can no longer name public sensors as outputs.
- ``POST /api/v3_0/assets`` and ``PATCH /api/v3_0/assets/<id>`` accept a ``parent_asset_id`` in another organisation only if the user may add assets under that parent and edit assets in the asset's own organisation (for a public asset: admins only), and ``PATCH`` refuses the asset itself or one of its descendants as its parent; both with ``422``. A ``PATCH`` that leaves the parent unchanged is not checked.
- ``POST /api/v3_0/assets/<id>/copy`` requires the right to edit assets in the organisation the copy lands in whenever that differs from the parent's organisation (``403``), and checks the copied flex-context and flex-model: references must point to a copied sensor, a sensor in the destination organisation or a public sensor (``422``), and the user needs the right to record data on output sensors outside the copy (``403``).
- The ``custom-scheduler`` attribute of an asset or sensor is only used if it names a registered scheduler; the ``{"module": …, "class": …}`` form is refused.
- ``GET /api/v3_0/sensors/<id>/schedules/<uuid>`` also requires read access on the asset or sensor the job was made for, and ``GET /api/v3_0/jobs/<uuid>`` shows a job whose asset or sensor cannot be resolved only to admins and admin-readers.

**Forecasts, reports and automations**

- ``POST /api/v3_0/sensors/<id>/forecasts/trigger`` and forecast automations refuse ``model-save-dir`` and ``output-path`` (``422``), accept only a limited set of ``model-params`` within bounds (``422`` otherwise), check regressors given as string ids, and require read access (``403``) on the organisations, assets and sensors named in ``annotation-regressors``.
- Report triggers and report automations refuse ``PandasReporter`` transformations that use methods or properties outside an allow-list of pure pandas transformations.
- ``POST /api/v3_0/assets/<id>/automations`` counts against the trigger rate limit. For users other than admins, creating an automation, changing its ``cron`` or activating it is refused (``422``) when its runs can be closer together than the server's minimum interval for its type (by default an hour for forecasting, a minute for ingestion and 15 minutes for other types).
- ``GET /api/v3_0/sources/<id>`` shows the data source of an automation on a public asset without its attributes, and such a data source can no longer be named as the ``source`` of another user's automation.

**Accounts and users**

- ``PATCH /api/v3_0/accounts/<id>`` answers ``403`` to users other than admins who change ``account_roles`` (sending the current roles again still works), and to plain members of the organisation; editing an organisation needs the account-admin role in it, the consultant role in its consultancy, or the admin role.
- ``PATCH /api/v3_0/users/<id>`` and ``PATCH /api/v3_0/users/<id>/password-reset`` answer ``403`` when the editor changes another user's ``email`` or ``active``, or resets their password, without holding (or being allowed to give and take) each of that user's roles. Sending an unchanged value is not checked. An email change is mailed to the previous address, and fails if that mail cannot be sent.
- Account-admins can give the ``consultant`` role only to users of an organisation with the ``Consultancy`` account role (``403`` otherwise).

v3.0-35 | November 11, 2026
""""""""""""""""""""""""""""

- ``POST /api/v3_0/assets/<id>/automations`` and ``PATCH /api/v3_0/assets/<id>/automations/<automation_id>`` now accept ``monitored``, which says whether ``flexmeasures monitor automations`` reports the automation's failed runs (``true`` by default), and the automation endpoints return it. Only the host's admins and the account-admins of the asset's organisation may create an unmonitored automation or switch monitoring off or on; others get a ``403``.
- Renamed ``schedule-revision`` to ``revision`` in automation responses and in each run listed under ``run-stats``. The field counts the resets of an automation's recurrence, not anything about schedules; it was released under the old name in v3.0-34 (FlexMeasures v1.1.0), and is read-only, so only clients reading it need to switch.
- Automations carry a ``critical`` flag, accepted by ``POST /api/v3_0/assets/<id>/automations`` and ``PATCH /api/v3_0/assets/<id>/automations/<automation-id>`` and reported in automation responses. It says whether a failed run is reported to the server's critical-automation-failure hooks, and changes nothing about how the automation runs or how its failures are retried.
- A run's entry in ``run-stats`` adds ``critical-failure-notified-at``: when those hooks were told about the run, or null.

v3.0-34 | November 05, 2026
""""""""""""""""""""""""""""

**Automations**

- Added ``GET /api/v3_0/assets/<id>/automations``, ``POST /api/v3_0/assets/<id>/automations``, ``GET /api/v3_0/assets/<id>/automations/<automation-id>``, ``PATCH /api/v3_0/assets/<id>/automations/<automation-id>`` and ``DELETE /api/v3_0/assets/<id>/automations/<automation-id>`` for listing, inspecting and managing an asset's automations, including the sensors an automation reads from and writes to. Managing them requires the same permission as writing data under the asset, and an automation may only involve sensors its creator can access: read access to the sensors it reads data from, and permission to record data on the sensors it writes to (a ``403`` otherwise). Creation and update accept a ``timezone``, in which the automation's cron expression is interpreted; it defaults to the asset's own timezone, taken from the asset's timezone attribute or one of its sensors, and to the server's ``FLEXMEASURES_TIMEZONE`` if the asset has neither.
- Automation responses report the IANA ``timezone``, a ``cursor`` (the most recent run the automation committed to, which advances just before queueing, so it does not indicate that queueing or the run itself succeeded), a ``next-run`` (the next scheduled run, excluding any catch-up run still pending, and null while the automation is inactive), both as clock times in the automation's own timezone, and a ``schedule-revision``, which counts the execution-affecting edits made to the automation's schedule. Their ``job-stats`` and ``redis-connection-err`` fields are spelled in kebab-case, like the rest.
- Automation detail responses add a ``run-stats`` object, summarising the automation's durable runs and describing the most recent ones: their scheduled time, dispatch state (``pending``, ``claimed``, ``partially_queued``, ``queued`` or ``failed``), execution state (``pending``, ``running``, ``succeeded``, ``failed`` or ``canceled``), attempt count, intended and queued job counts, timestamps, last error, latest attempt, and the individual jobs they created. They also report the data generator's stored configuration as ``config`` on the automation's ``source``, such as the model a forecaster trains and the period it trains over.
- ``GET /api/v3_0/assets/<id>/automations`` also lists the automations of the assets below the asset, at any depth, as far as the caller may read them, and each entry names the asset it is defined on in ``asset`` and ``asset-name``. Pass ``include-child-assets=false`` to list only the asset's own automations.
- Added ``POST /api/v3_0/assets/<id>/automations/<automation-id>/trigger``, to run one automation now, once, on top of its recurring runs, which leaves its recurrence alone and works for inactive automations, too. The response is the standard job response, extended with ``n-jobs``: how many jobs the run queued. Triggering requires the same permission as writing data under the asset, and falls under the trigger rate limit.
- ``POST /api/v3_0/assets/<id>/automations`` accepts ``source``, the ID of an existing data source to reuse, instead of a ``data-generator`` and its ``config``; the automation then runs the data generator the source stores, and records its results under that same source. Naming a source is refused with a ``403`` unless the caller may read it, and with a ``422`` where it is combined with ``data-generator`` or ``config``, where it stores no data generator of the automation's type, or where the automation schedules (a schedule automation's source follows from the asset and the flex config). This holds for automation types registered by a plugin, too.
- ``POST /api/v3_0/assets/<id>/copy`` now copies the automations of each copied asset, too, inactive and with a fresh cursor, so a copy inherits neither the original's run history nor its queued jobs. Sensor references in a copied automation's parameters and generator configuration are pointed at the copied sensors; a reference to a sensor outside the copied assets is kept only where both the destination organisation and the user making the copy may read it. A copy that lands in another organisation records under a data source of that organisation. Schedule automations are skipped for now, as is any automation that cannot be copied safely, and the response lists each skipped one under a new ``skipped-automations`` field, as ``id``, ``name``, ``asset`` and ``reason``.

**Data sources and sensor data**

- Added ``GET /api/v3_0/sources/<id>`` to show the full record of one data source, including the attributes in which data generators store their configuration.
- ``GET /api/v3_0/sources`` now accepts ``filter``, matching search terms against a source's name, its model and its id prefix, ``type``, narrowing the list to one source type, and ``limit``, returning only that many sources, the most recently created ones first. The ``types`` in the response still cover every source the caller may read.
- ``GET /api/v3_0/sources`` and ``GET /api/v3_0/sources/<id>`` now decide access per data source: a source is readable when it belongs to an organisation the caller may read, when an automation they may read computes under it, or when it has recorded data on a sensor they may read. The listing holds only the first two kinds, which are the sources the caller may reuse for an automation of their own, and ``attributes`` is returned only for those, because a data generator's configuration names the sensors it runs on. A data source which names no organisation is no longer readable by every authenticated user for that reason alone.
- Data sources returned by ``GET /api/v3_0/sources`` and ``GET /api/v3_0/sources/<id>`` now carry the ``account_id`` of the organisation they record for, where only sources of type ``user`` used to. Source filters that select by organisation, such as ``source-account`` on ``GET /api/v3_0/sensors/<id>/data`` and inside sensor references in a flex-model or flex-context, therefore also match data computed by forecasters, schedulers and reporters. A source belonging to no organisation is one the host runs for everyone.
- ``POST /api/v3_0/sensors/<id>/data/upload`` now accepts ``prior``, as ``POST /api/v3_0/sensors/<id>/data`` does: all uploaded data has been recorded prior to this belief time. It cannot be combined with ``belief-time-measured-instantly``.
- A sensor reference inside a flex-model or flex-context takes the keys listed under :ref:`api_notation` and no others: an unknown key now gets a ``422`` naming the nearest key the reference does take, rather than being read past. Mind the source filters: a data request takes ``"source"`` and ``"source-type"``, each naming one value, while a sensor reference takes ``"sources"`` and ``"source-types"``, each with a list.
- Deleting a sensor leaves ``"sensor": null`` in the stored flex-model and flex-context references to it that carry a default, bounds or source filters, which ``GET /api/v3_0/assets/<id>`` returns as such (see :ref:`deleted_referenced_sensor`). A sensor reference with ``"sensor": null`` sent to the API gets a ``422``, so a flex-context or flex-model holding one can only be saved again once a sensor is picked for it.
- ``GET /api/v3_0/sensors/<id>/stats`` now reports an ``All sources`` entry summarising every data source, whenever more than one recorded. Its mean divides by the values that were summed, not by ``Number of values``, which also counts rows holding NaN.
- Added ``DELETE /api/v3_0/sensors/<id>/annotations``, which deletes a sensor's annotations, optionally only those of one ``source`` or lying entirely between ``start`` and ``end``, and reports how many it removed as ``deleted``. An annotation that is also registered on another sensor, an asset or an account is only removed from this sensor. It requires permission to delete the sensor, like ``DELETE /api/v3_0/sensors/<id>/data``.
- ``DELETE /api/v3_0/sensors/<id>/data`` now takes ``end`` for the end of the period to delete data from, as ``DELETE /api/v3_0/sensors/<id>/annotations`` does and in line with every other time window in the API. Its former name ``until`` is still accepted, but deprecated.
- ``POST /api/v3_0/accounts/<id>/annotations``, ``POST /api/v3_0/assets/<id>/annotations`` and ``POST /api/v3_0/sensors/<id>/annotations`` now accept an ``end`` equal to the ``start``, which makes an instantaneous annotation, where they used to reply with a ``422``. An ``end`` before the ``start`` is still refused.

**Plans and rate limits**

- The default rate limit, which applies to every endpoint, is now counted per account rather than per user, so that all users and integrations (anything calling the API with a token) of an account share one budget. Unauthenticated requests are still counted per IP address, and a consultant counts against their own account, also when acting on a client account's assets. The trigger limit is unaffected.
- Requests which the UI makes with a user's session, rather than with an API token, count against a budget of their own, per user (``FLEXMEASURES_UI_RATE_LIMIT``), rather than against the account's default rate limit.

**Reporting**

- Added ``POST /api/v3_0/assets/<id>/reports/trigger`` to queue a one-off report as a background job. It returns ``202 Accepted`` with the canonical ``job`` and ``job-url`` fields, and shares the trigger rate limit with forecast and schedule endpoints.

**Assets, jobs and charts**

- ``PATCH /api/v3_0/assets/<id>`` no longer changes an asset's account. The deprecated ``account_id`` field is still accepted for compatibility when it matches the asset's current account; omit it in new requests. To transfer an asset and its children to another account, use ``flexmeasures edit transfer-ownership``.
- ``GET /api/v3_0/assets/<id>/jobs`` now accepts ``page`` and ``per-page`` to return jobs newest first, with ``num-records`` and ``filtered-records`` counts. Paginated results can be sorted by enqueue time or queue with ``sort-by`` and ``sort-dir``. Requests without ``page`` retain the full list and previous response shape.
- ``GET /api/v3_0/assets/<id>/jobs`` also lists the jobs of the assets below the asset, at any depth, as far as the caller may read them; pass ``include-child-assets=false`` to list only the asset's own jobs. Its entries include ``created_via`` provenance, and the automation that created a job only where the caller may read that automation.
- ``GET /api/v3_0/jobs/<uuid>`` reports, for a finished reporting or scheduling job, how many beliefs it computed and how many it recorded, per output sensor. A reporting job's ``result`` is an object holding an ``outputs`` list, and a scheduling job's ``result`` gains the same ``outputs`` list, next to its unchanged ``num-beliefs`` (the total of ``num-computed-beliefs`` across ``outputs``). Each entry holds the ``sensor`` (its ID), ``num-computed-beliefs`` and ``num-recorded-beliefs``. The recorded count leaves out beliefs that were already on record (and NaN values), so a rerun that only repeats what is on record records 0 of the beliefs it computed.
- ``GET /api/v3_0/assets/<id>/jobs`` renames its ``redis_connection_err`` field, which shipped in v1.0.0, to ``redis-connection-err``, as the automation endpoints spell it. It is read by FlexMeasures' own UI rather than by the FlexMeasures client.
- ``GET /api/v3_0/assets`` now scopes a listing the way its parameters say. ``num-records`` respects the ``root`` and ``depth`` constraints, where it used to count every asset in the account and asset-type scope. And an explicit ``include_public=false`` is now honoured, also next to ``all_accessible`` or ``root``; leaving the parameter out keeps the behaviour it had, where ``all_accessible`` and ``root`` include public assets and a listing of a single account does not.
- ``GET /api/v3_0/sensors/<id>/status`` now accepts an optional ``asset`` query parameter, naming the asset whose status page the sensor is reported on. It only affects the reported ``relation``, which used to claim that the sensor belongs to the asset shown, also for a sensor that is only listed because the asset's flex-context or graphs page refers to it. Reading the status of a sensor in the context of an asset requires read permission on that asset, too.
- ``GET /api/v3_0/sensors/<id>/status`` now returns ``missing-members`` for reporter data whose most recent aggregate of a device group, old enough to count as stale, had to leave out members that did not report: the ``id``, ``name`` and ``asset-name`` of each of those sensors. The field is left out where no member is missing.
- ``GET /api/v3_0/assets/<id>/chart`` now answers an unknown ``chart-type`` with a ``422``.

**Errors**

- A request for a URL under ``/api`` that matches no route (such as a typo in the URL, or an API version that does not exist) is now answered with a JSON ``404``, with ``message`` and ``status`` fields, like any other API error. So is a request with a method that an API route does not take, with a JSON ``405``. Both used to get the HTML error page, unless the request carried a JSON content type.

v3.0-33 | September 9, 2026
"""""""""""""""""""""""""""
- The ``resolution`` field is now rejected with a ``422 (Unprocessable Entity)`` response unless it spans a positive amount of time. This applies wherever the API accepts one: as a query parameter on ``GET /api/v3_0/sensors/<id>/data`` and on the ``chart_data`` endpoints under ``api/dev``, and in the request body of the ``POST`` schedule trigger endpoints. Previously, a zero resolution (such as ``PT0S``) either crashed the request with a ``500`` or was silently ignored, and a negative resolution returned an empty set of values.

v3.0-32 | August 25, 2026
"""""""""""""""""""""""""
- API endpoints are now rate-limited. A request which exceeds a limit is answered with a ``429 (Too Many Requests)`` status code and a ``Retry-After`` header stating how many seconds to wait. Responses also carry ``X-RateLimit-*`` headers, describing the limit that applied, how much of it is left, and when it resets. A stricter limit applies to ``POST /assets/<id>/schedules/trigger``, ``POST /sensors/<id>/schedules/trigger`` and ``POST /sensors/<id>/forecasts/trigger`` than to other endpoints; the health endpoints are exempt. Per-account overrides are set by assigning the account a plan (a ``Plan`` database row), rather than through an account attribute.
- Introduced the ``inflexible-consumption`` and ``inflexible-production`` flex-context fields, which make explicit how the sign of each inflexible device's power data should be read: positive values denote consumption resp. production. Each entry is a sensor reference (``{"sensor": <id>}``), optionally with source filters (``source-types``, ``exclude-source-types``, ``sources``, ``source-account``). Deprecated the ``inflexible-device-sensors`` field (a list of bare sensor IDs, whose sign convention is read from each sensor's ``consumption_is_positive`` attribute); it remains supported, but cannot be combined with the new fields in one flex-context.
- Added a ``role`` query parameter to ``GET /api/v3_0/accounts`` for filtering accessible organisations by account role.
- Sensor references on variable-quantity flex-model and flex-context fields (such as ``soc-minima``, ``soc-maxima``, the capacity fields and the price fields) may now include a ``default`` fallback quantity, e.g. ``{"sensor": 50, "default": "0 kWh"}``. It fills the time slots for which the referenced sensor holds no value. Note that this fills *every* such slot, so a sensor recording only occasional setpoints becomes densely constrained. The field is not (yet) applied to sensor references on ``inflexible-consumption``/``inflexible-production`` or to forecaster regressors. Take particular care with a fallback of ``0`` on a ``consumption-capacity`` or ``production-capacity``: if the sensor holds no value for the whole scheduling window, the resulting all-zero capacity is read as a physical statement about the device and enforced strictly (see :ref:`the flex-model capacity fields <flex_models_and_schedulers>`), rather than as a limit that may be breached at a price.
- Extended ``GET /api/v3_0/sensors/<id>/schedules/<uuid>`` with an opt-in ``reaction`` field: when the device's flex-model set the new boolean field ``react``, each schedule value is accompanied by an object with ``reference`` (the uncontrolled power the plan is balanced against: the uncontrolled forecast plus the plans of flexible devices without ``react``) and ``curve`` (the device's setpoint per deviation from the reference, as ``[deviation, setpoint]`` pairs, linear between them, flat beyond the ends, with a repeated deviation for a jump between operation modes), in the same unit and sign convention as the schedule values. The ``react`` and ``band`` of the release candidates are still served, for their clients, now derived from the curve, but no longer documented, and are removed in FlexMeasures v1.2.2. The client sets the device to the curve's value at ``m_uncontrolled - reference``, with ``m_uncontrolled = meter - sum of the power of the devices that set react``, and triggers a new schedule once absorbing has made the state of charge drift from the plan, or a deviation goes beyond the curve's ends. A trigger without ``react`` gets today's response. Where the device belongs to a group of devices with its own capacities (a feeder, a hybrid inverter), the object also lists its ``groups``, each with its ``group`` reference (as in the flex-model), its ``members`` (sensor references), its ``reference`` (the group's planned flow) and its ``range`` (how far that flow may deviate), which the client keeps the group within, and, for a breach-priced limit, a ``curve`` of how far breaching it pays per deviation of the uncontrolled power, which widens that range. This field is experimental and not part of the stable API v3: its design may still change, without a deprecation period. Every schedule response now also states its ``sign-convention``, the convention of its values and of any reaction objects: ``consumption-positive`` or ``production-positive``, also where the request left it at the default, and for a ``wysiwyg`` request the convention in which the sensor stores its values; a deviation is the uncontrolled power minus the reference in that convention. See `PR #2905 <https://github.com/FlexMeasures/flexmeasures/pull/2905>`_, `PR #2965 <https://github.com/FlexMeasures/flexmeasures/pull/2965>`_ and `PR #2986 <https://github.com/FlexMeasures/flexmeasures/pull/2986>`_.
- Extended ``GET /api/v3_0/jobs/<uuid>`` with a ``result`` field containing ``unresolved`` and ``resolved`` arrays, each keyed by asset ID. For scheduling jobs, this surfaces soft state-of-charge constraint analysis: ``soc-minima`` and ``soc-maxima`` violations (with a ``violation`` magnitude) or satisfied constraints (with a ``margin`` headroom). Both arrays are empty when no SoC constraints were defined.
- **Field canonicalization** for background job tracking:
  * The ``job`` field is now the canonical way to identify background jobs returned by `/sensors/<id>/schedules/trigger`, `/assets/<id>/schedules/trigger`, and `/sensors/<id>/forecasts/trigger` endpoints. If applicable, the triggered response now also returns a ``results-url`` pointing to the sensor-specific results endpoint, alongside the generic ``job-url``.
  * Legacy ``schedule`` field (in scheduling endpoints) and ``forecast`` field (in forecasting endpoints) remain in responses, unchanged, for backward compatibility. New clients should prefer ``job``; see :ref:`api_background_jobs` for the full response format and the "Planned API v4" discussion linked from :ref:`api_deprecation` for where and when their removal is being tracked.
- ``GET /api/v3_0/jobs/<uuid>`` now returns ``202 Accepted`` while a job is queued or running, ``422 Unprocessable Entity`` for failed jobs, and ``200 OK`` for finished jobs. See :ref:`api_background_jobs` for the response format and polling flow.
- ``GET /api/v3_0/jobs/<uuid>`` now also returns kebab-case metadata fields such as ``func-name`` and ``enqueued-at``, alongside the existing snake_case fields (``func_name``, ``enqueued_at``, etc.), which remain unchanged for backward compatibility. New clients should prefer the kebab-case fields.
- Sensor-data ingestion normally uses a connected ingestion worker, and scheduling and forecasting triggers normally return ``202 Accepted``. As a compatibility exception, configured legacy clients receive synchronous ingestion, ``200 OK`` from these triggers, and the legacy ``400`` response while polling an unfinished schedule. Configure this with ``FLEXMEASURES_LEGACY_JOB_RESPONSES_MAX_INCOMPATIBLE_CLIENT_VERSION``.
- Breaking: the built-in storage fallback scheduler has been retired. ``GET /api/v3_0/sensors/<id>/schedules/<uuid>`` now returns ``400`` with the failure reason for an infeasible storage schedule instead of a ``303`` redirect to (or an automatic follow of) a fallback schedule. ``FLEXMEASURES_FALLBACK_REDIRECT`` remains relevant only for custom schedulers that still define a fallback scheduler.
- Breaking: the specific ``relax-soc-constraints`` and ``relax-site-capacity-constraints`` flags now follow the umbrella ``relax-constraints`` flag unless they are set explicitly, in which case they take precedence for their respective constraints, in either direction (previously, these flags were independent opt-ins defaulting to ``false``). Also fixed: explicitly set breach prices (including zero prices) are no longer overwritten with default breach prices when relaxation is enabled, and when only one breach price of the ``soc-minima``/``soc-maxima`` (or site capacity) pair is set explicitly, the other one still gets its default breach price.
- Added a ``group`` field to the storage flex-model, accepted by the `/assets/(id)/schedules/trigger <../api/v3_0.html#post--api-v3_0-assets-id-schedules-trigger>`_ (POST) endpoint, referencing a power sensor representing a group of devices (e.g. a shared inverter or feeder). The group's ``power-capacity`` is enforced as a hard constraint on the group's aggregate power, while its ``consumption-capacity``/``production-capacity`` are enforced as soft constraints with default breach prices; the group's scheduled aggregate power is saved to the group sensor.
- The ``group`` field also accepts a ``{"asset": <id>}`` reference (besides ``{"sensor": <id>}``), pointing at an asset whose own (DB-stored) flex-model defines the group's constraints. Such a group defines no power sensor of its own; its aggregate schedule is instead saved via its ``consumption``/``production`` output sensor references, following the same conventions as any other asset-only flex-model entry. This lets the entire flex-model for a device tree (including groups) live in the DB, with ``flex-model`` omitted or empty on the trigger request.
- Fixed: `/assets/(id)/schedules/trigger <../api/v3_0.html#post--api-v3_0-assets-id-schedules-trigger>`_ (POST) now also accepts the legacy ``force_new_job_creation`` field name (in addition to ``force-new-job-creation``), matching the sensor-level trigger endpoint. Previously, only the sensor-level endpoint accepted both spellings.
- Several query parameters now additionally accept a canonical spelling (hyphenated where applicable), while the legacy underscored spelling keeps working: ``per_page``/``per-page``, ``sort_by``/``sort-by``, ``sort_dir``/``sort-dir`` (all paginated list endpoints), ``account_id``/``account`` and ``asset_id``/``asset`` (``GET /sensors``, ``GET /assets``, ``GET /users``), and ``beliefs_before``/``prior`` (``GET /assets/<id>/chart``, ``GET /assets/<id>/chart_data``, ``GET /assets/<id>/chart_annotations``, and their sensor equivalents under ``api/dev``), matching the name already used for the same concept elsewhere in the API (see :ref:`beliefs`). New clients should prefer the canonical form.
- ``GET /assets/<id>/chart_annotations`` and ``GET /sensors/<id>/chart_annotations`` now also accept a ``beliefs_after`` query parameter, matching their sibling ``chart``/``chart_data`` endpoints; the asset endpoint previously accepted neither ``beliefs_after`` nor (a working) ``prior``/``beliefs_before``.
- The ``chart``, ``chart_data`` and ``chart_annotations`` endpoints (``GET /assets/<id>/...`` and their sensor equivalents under ``api/dev``) rename ``event_starts_after``/``event_ends_before`` to ``start``/``end`` and hyphenate their remaining underscored query parameters (e.g. ``include_data``/``include-data``, ``dataset_name``/``dataset-name``, ``compress_json``/``compress-json``); legacy spellings keep working throughout. These endpoints also accept a new ``duration`` field: provide any two of ``start``, ``end`` and ``duration``, and the third is derived. ``beliefs_after`` is intentionally left out of the generated Sphinx and Swagger/OpenAPI documentation for these endpoints, as it has no established canonical name and no known caller needs it; it remains a working (undocumented) field.

v3.0-31 | 2026-06-01
""""""""""""""""""""
 - Support filtering assets and sensors by ID prefix in the ``filter`` query parameter of ``GET /assets``, ``GET /assets/<id>/sensors`` and ``GET /sensors``.

v3.0-31 | 2026-06-01
""""""""""""""""""""
- Added a unified job status endpoint ``GET /api/v3_0/jobs/<uuid>`` that returns the current execution status and a human-readable result message for any background job (scheduling, forecasting, etc.) identified by its UUID.
- Switched from ``force_new_job_creation`` to ``force-new-job-creation`` (maintaining backwards compatibility) and added the field to `/assets/(id)/schedules/trigger` (POST) endpoint, too.
- Support both snake_case and kebab-case fields in `/sensors/<id>/data` (GET), while only documenting the kebab-case ones.
- The ``consumption`` and ``production`` flex-model fields for the ``StorageScheduler`` now act as output sensors: the scheduler writes the resulting power schedule to those sensors, with unit conversion and resampling applied. When only one of the two is defined, the full power profile is written (sign-inverted for the production sensor). When both are defined, the schedule is split into its non-negative (consumption) and non-positive (production) parts.
- Added a ``sign-convention`` query parameter to ``GET /sensors/<id>/schedules/<uuid>`` with three modes: ``consumption-positive`` (default, unchanged behaviour), ``production-positive``, and ``wysiwyg`` (sign of database values and as seen in UI charts).

v3.0-30 | 2026-04-15
""""""""""""""""""""
- Added ``unit`` field to the `/sensors/<id>/schedules/<uuid>` (GET) endpoint for fetching a schedule, to get the schedule in a different unit still compatible to the sensor unit.
- Added ``prior`` field to the `/sensors/<id>/forecasts/trigger` (POST) endpoint, to forecast from a given time in the past.
- Added ``FlexMeasures-Version`` response header to all API responses, containing the current server version (e.g. ``FlexMeasures-Version: 0.32.0``).
- Added ``API-Version`` response header to all API responses under ``/api/v3_0``, containing the API version (e.g. ``API-Version: v3_0``).


v3.0-29 | 2026-02-28
""""""""""""""""""""

- Added two new forecasting API endpoints:

  * `POST /sensors/<id>/forecasts/trigger` — queue forecasting jobs for a sensor
  * `GET /sensors/<id>/forecasts/<uuid>` — retrieve job status and forecast results

  These endpoints enable programmatic triggering and retrieval of forecasts via the REST API.

- Added three new API endpoints to create annotations for accounts, assets, and sensors:

  * `POST /accounts/(id)/annotations <api/v3_0.html#post--api-v3_0-accounts-id-annotations>`_
  * `POST /assets/(id)/annotations <api/v3_0.html#post--api-v3_0-assets-id-annotations>`_
  * `POST /sensors/(id)/annotations <api/v3_0.html#post--api-v3_0-sensors-id-annotations>`_

- Schedules are no longer saved upside down.
- Support saving the aggregate power schedule by referencing a power sensor in the ``flex-context`` (new field ``aggregate-power``).
- Added ``root`` and ``depth`` fields to the `/assets` (GET) endpoint for listing assets, to allow selecting descendants of a given root asset up to a given depth.
- Added ``fields`` field to the `/assets` (GET) and `/assets/public` endpoints, to transfer less data by default (will be fully active, i.e. also returning less fields per default, in v0.32).
- Return validation errors instead of database errors for fields that map to database objects.

v3.0-28 | 2025-10-14
""""""""""""""""""""
- Moved documentation to OpenAPI standard (incl. smaller improvements), each instance now provides a Swagger UI.

v3.0-27 | 2025-09-16
""""""""""""""""""""
- Fix schema validation in `PATCH /assets/<id>`.

v3.0-26 | 2025-09-10
""""""""""""""""""""
- Added endpoint `POST /users`.
- Added endpoint `GET /assets/types`.
- Added endpoints `GET /sensors/<id>/data` and `POST /sensors/<id>/data`.
- Moved endpoints `GET /sensors/data` and `POST /sensors/data` into deprecation. Their URL does not align with the style of other endpoints, and they rely on entity addresses instead of IDs, which has been confusing users (a concept we are fading out).


v3.0-25 | 2025-07-24
""""""""""""""""""""
- Removed /play blueprint with endpoint `PUT /restoreData`.


v3.0-24 | 2025-06-10
""""""""""""""""""""
- New API endpoint `[POST] /assets/(id)/schedules/trigger <api/v3_0.html#post--api-v3_0-assets-id-schedules-trigger>`_ to schedule a site with multiple flexible devices.
- Introduce new ``relax-constraints`` field in the ``flex-context`` to relax all eligible constraints with default breach prices.
- Updated message for 404 Not Found on endpoints for managing assets: `/assets` (GET, POST) and `/assets/<id>` (GET, PATCH, DELETE).


v3.0-23 | 2025-04-08
""""""""""""""""""""

- Support saving the scheduled :abbr:`SoC (state of charge)` by referencing an appropriate sensor in the ``flex-model`` field ``state-of-charge``.
- Introduce new price fields in the ``flex-context`` in order to relax device-level power constraints in the ``device-model``:

  - ``consumption-breach-price``: if set, the ``consumption-capacity`` is used as a soft constraint.
  - ``production-breach-price``: if set, the ``production-capacity`` is used as a soft constraint.
  - In both cases, the price is applied both to (the height of) the highest breach in the planning window (as a per-kW price) and to (the area of) each breach that occurs (as a per-kW price per hour).
    That means both high breaches and long breaches are penalized.

v3.0-22 | 2025-03-17
""""""""""""""""""""

- Introduce new price fields in the ``flex-context`` in order to relax SoC constraints in the ``device-model``:

  - ``soc-minima-breach-price``: if set, the ``soc-minima`` are used as a soft constraint.
  - ``soc-maxima-breach-price``: if set, the ``soc-maxima`` are used as a soft constraint.
  - In both cases, the price is applied both to (the height of) the highest breach in the planning window (as a per-kWh price) and to (the area of) each breach that occurs (as a per-kWh price per hour).
    That means both high breaches and long breaches are penalized.

- Fixed two alternatives for expressing a variable quantity as a time series; specifically, those involving the ``duration`` field.

v3.0-22 | 2024-12-27
""""""""""""""""""""

- Allow using numeric values for ``flex-model`` fields accepting dimensionless quantities.

v3.0-21 | 2024-12-16
""""""""""""""""""""

- Introduce new fields for defining capacity contracts and peak contracts in the ``flex-context``, used for scheduling against multiple contractual commitments simultaneously:

  - ``site-consumption-breach-price``: if set, the ``site-consumption-capacity`` is used as a soft constraint.
    The price is applied both to (the height of) the highest breach in the planning window (as a per-kW price) and to (the area of) each breach that occurs (as a per-kW price per hour).
    That means both high breaches and long breaches are penalized.
  - ``site-production-breach-price``: if set, the ``site-production-capacity`` is used as a soft constraint.
    The price is applied both to (the height of) the highest breach in the planning window (as a per-kW price) and to (the area of) each breach that occurs (as a per-kW price per hour).
    That means both high breaches and long breaches are penalized.
  - ``site-peak-consumption-price``: consumption peaks above the ``site-peak-consumption`` are penalized against this per-kW price.
  - ``site-peak-production-price``: production peaks above the ``site-peak-production`` are penalized against this per-kW price.
  - ``site-peak-consumption``: current peak consumption; costs from peaks below it are considered sunk costs.
  - ``site-peak-production``: current peak production; costs from peaks below it are considered sunk costs.

v3.0-20 | 2024-09-18
""""""""""""""""""""

-  Introduce (optional) pagination to the endpoint `/assets` (GET), also adding the `all_accessible` option to allow querying all accessible accounts in one go.


v3.0-19 | 2024-08-13
""""""""""""""""""""

- Allow passing a fixed price in the ``flex-context`` using the new fields ``consumption-price`` and ``production-price``, which are meant to replace the ``consumption-price-sensor`` and ``production-price-sensor`` fields, respectively.
- Allow posting a single instantaneous belief as a list of one element to `/sensors/data` (POST).
- Allow setting a SoC unit directly in some fields (formerly ``Float`` fields, and now ``Quantity`` fields), while still falling back on the contents of the ``soc-unit`` field, for backwards compatibility:

  - ``soc-at-start``
  - ``soc-min``
  - ``soc-max``

- Allow setting a unit directly in fields that already supported passing a time series:

  - ``soc-maxima``
  - ``soc-minima``
  - ``soc-targets``

- Allow passing a time series in fields that formerly only accepted passing a fixed quantity or a sensor reference:

  - ``power-capacity``
  - ``consumption-capacity``
  - ``production-capacity``
  - ``charging-efficiency``
  - ``discharging-efficiency``
  - ``storage-efficiency``
  - ``soc-gain``
  - ``soc-usage``

- Added API notation section on variable quantities.
- Updated section on scheduling; specifically, most flex-context and flex-model fields are now variable quantity fields, so a footnote now explains the few fields that aren't (yet) a variable quantity field.
- Removed section on singular vs plural keys, which is no longer valid for crucial endpoints.

v3.0-19 | 2024-08-09
""""""""""""""""""""

- Allow setting a SoC unit directly in some fields (formerly ``Float`` fields, and now ``Quantity`` fields), while still falling back on the contents of the ``soc-unit`` field, for backwards compatibility:

  - ``soc-at-start``
  - ``soc-min``
  - ``soc-max``

- Allow setting a unit directly in fields that already supported passing a time series:

  - ``soc-maxima``
  - ``soc-minima``
  - ``soc-targets``

- Allow passing a time series in fields that formerly only accepted passing a fixed quantity or a sensor reference:

  - ``power-capacity``
  - ``consumption-capacity``
  - ``production-capacity``
  - ``charging-efficiency``
  - ``discharging-efficiency``
  - ``storage-efficiency``
  - ``soc-gain``
  - ``soc-usage``


v3.0-18 | 2024-03-07
""""""""""""""""""""

- Add support for providing a sensor definition to the ``soc-minima``, ``soc-maxima`` and ``soc-targets`` flex-model fields for `/sensors/<id>/schedules/trigger` (POST).

v3.0-17 | 2024-02-26
""""""""""""""""""""

- Add support for providing a sensor definition to the ``site-power-capacity``, ``site-consumption-capacity`` and ``site-production-capacity`` flex-context fields for `/sensors/<id>/schedules/trigger` (POST).

v3.0-16 | 2024-02-26
""""""""""""""""""""

- Fix support for providing a sensor definition to the ``power-capacity`` flex-model field for `/sensors/<id>/schedules/trigger` (POST).

v3.0-15 | 2024-01-11
""""""""""""""""""""

- Support setting SoC constraints in the flex model for a given time period rather than a single datetime, using the new ``start``, ``end`` and/or ``duration`` fields of ``soc-maxima``, ``soc-minima`` and ``soc-targets``.

v3.0-14 | 2023-12-07
""""""""""""""""""""

- Fix API version listing (GET /api/v3_0) for hosts running on Python 3.8.

v3.0-13 | 2023-10-31
""""""""""""""""""""

- Read access to accounts, assets and sensors is given to external consultants (users with the *consultant* role who belong to a different organisation account) in case a consultancy relationship has been set up.
- The `/accounts/<id>` (GET) endpoint includes the account ID of its consultancy.
- Introduced the ``site-consumption-capacity`` and ``site-production-capacity`` to the ``flex-context`` field for `/sensors/<id>/schedules/trigger` (POST).

v3.0-12 | 2023-09-20
""""""""""""""""""""

- Introduced the ``power-capacity`` field under ``flex-model``, and the ``site-power-capacity`` field under ``flex-context``, for `/sensors/<id>/schedules/trigger` (POST).

v3.0-11 | 2023-08-02
""""""""""""""""""""

- Added REST endpoint for fetching one sensor: `/sensors/<id>` (GET)
- Added REST endpoint for adding a sensor: `/sensors` (POST)
- Added REST endpoint for patching a sensor: `/sensors/<id>` (PATCH)
- Added REST endpoint for deleting a sensor: `/sensors/<id>` (DELETE)

v3.0-10 | 2023-06-12
""""""""""""""""""""

- Introduced new ``flex-model`` fields for `/sensors/<id>/schedules/trigger` (POST):

  - ``storage-efficiency``
  - ``soc-minima``
  - ``soc-maxima``

- Introduced the ``database_redis`` optional field to the response of the endpoint `/health/ready` (GET).

v3.0-9 | 2023-04-26
"""""""""""""""""""

- Added missing documentation for the public endpoints for authentication and listing active API versions.
- Added REST endpoint for listing available services for a specific API version: `/api/v3_0` (GET). This functionality is similar to the *getService* endpoint for older API versions, but now also returns the full URL for each available service.

v3.0-8 | 2023-03-23
"""""""""""""""""""

- Added REST endpoint for listing accounts and their account roles: `/accounts` (GET)
- Added REST endpoint for showing an account and its account roles: `/accounts/<id>` (GET)

v3.0-7 | 2023-02-28
"""""""""""""""""""

- Fix premature deserialization of ``flex-context`` field for `/sensors/<id>/schedules/trigger` (POST).

v3.0-6 | 2023-02-01
"""""""""""""""""""

- Sunset all fields that were moved to ``flex-model`` and ``flex-context`` fields to `/sensors/<id>/schedules/trigger` (POST). See v3.0-5.

v3.0-5 | 2023-01-04
"""""""""""""""""""

- Introduced ``flex-model`` and ``flex-context`` fields to `/sensors/<id>/schedules/trigger` (POST). They are dictionaries and group pre-existing fields:

    - ``soc-at-start`` -> send in ``flex-model`` instead
    - ``soc-min`` -> send in ``flex-model`` instead
    - ``soc-max`` -> send in ``flex-model`` instead
    - ``soc-targets`` -> send in ``flex-model`` instead
    - ``soc-unit`` -> send in ``flex-model`` instead
    - ``roundtrip-efficiency`` -> send in ``flex-model`` instead
    - ``prefer-charging-sooner`` -> send in ``flex-model`` instead
    - ``consumption-price-sensor`` -> send in ``flex-context`` instead
    - ``production-price-sensor`` -> send in ``flex-context`` instead
    - ``inflexible-device-sensors`` -> send in ``flex-context`` instead

- Introduced the ``duration`` field to `/sensors/<id>/schedules/trigger` (POST) for setting a planning horizon explicitly.
- Allow posting ``soc-targets`` to `/sensors/<id>/schedules/trigger` (POST) that exceed the default planning horizon, and ignore posted targets that exceed the max planning horizon.
- Added a subsection on deprecating and sunsetting to the Introduction section.
- Added a subsection on describing flexibility to the Notation section.

v3.0-4 | 2022-12-08
"""""""""""""""""""

- Allow posting ``null`` values to `/sensors/data` (POST) to correctly space time series that include missing values (the missing values are not stored).
- Introduced the ``source`` field to `/sensors/data` (GET) to obtain data for a given source (ID).
- Fixed the JSON wrapping of the return message for `/sensors/data` (GET).
- Changed the Notation section:

    - Rewrote the section on filtering by source (ID) with a deprecation notice on filtering by account role and user ID.

v3.0-3 | 2022-08-28
"""""""""""""""""""

- Introduced ``consumption_price_sensor``, ``production_price_sensor`` and ``inflexible_device_sensors`` fields to `/sensors/<id>/schedules/trigger` (POST).

v3.0-2 | 2022-07-08
"""""""""""""""""""

- Introduced the "resolution" field to `/sensors/data` (GET) to obtain data in a given resolution.

v3.0-1 | 2022-05-08
"""""""""""""""""""

- Added REST endpoint for checking application health (readiness to accept requests): `/health/ready` (GET).

v3.0-0 | 2022-03-25
"""""""""""""""""""

- Added REST endpoint for listing sensors: `/sensors` (GET).
- Added REST endpoints for managing sensor data: `/sensors/data` (GET, POST).
- Added REST endpoints for managing assets: `/assets` (GET, POST) and `/assets/<id>` (GET, PATCH, DELETE).
- Added REST endpoints for triggering and getting schedules: `/sensors/<id>/schedules/<uuid>` (GET) and `/sensors/<id>/schedules/trigger` (POST).
- [**Breaking change**] Switched to plural resource names for REST endpoints:  `/users/<id>` (GET, PATCH) and `/users/<id>/password-reset` (PATCH).
- [**Breaking change**] Deprecated the following endpoints (NB replacement endpoints mentioned below no longer require the message "type" field):

    - *getConnection* -> use `/sensors` (GET) instead
    - *getDeviceMessage* -> use `/sensors/<id>/schedules/<uuid>` (GET) instead, where <id> is the sensor id from the "event" field and <uuid> is the value of the "schedule" field returned by `/sensors/<id>/schedules/trigger` (POST)
    - *getMeterData* -> use `/sensors/data` (GET) instead, replacing the "connection" field with "sensor"
    - *getPrognosis* -> use `/sensors/data` (GET) instead, replacing the "connection" field with "sensor"
    - *getService* -> use `/api/v3_0` (GET) instead (since v3.0-9), or consult the public API documentation instead, at https://flexmeasures.readthedocs.io
    - *postMeterData* -> use `/sensors/data` (POST) instead, replacing the "connection" field with "sensor"
    - *postPriceData* -> use `/sensors/data` (POST) instead, replacing the "market" field with "sensor"
    - *postPrognosis* -> use `/sensors/data` (POST) instead, replacing the "connection" field with "sensor"
    - *postUdiEvent* -> use `/sensors/<id>/schedules/trigger` (POST) instead, where <id> is the sensor id from the "event" field, and rename the following fields:

        - "datetime" -> "start"
        - "value -> "soc-at-start"
        - "unit" -> "soc-unit"
        - "targets" -> "soc-targets"
        - "soc_min" -> soc-min"
        - "soc_max" -> soc-max"
        - "roundtrip_efficiency" -> "roundtrip-efficiency"

    - *postWeatherData* -> use `/sensors/data` (POST) instead
    - *restoreData*

- Changed the Introduction section:

    - Rewrote the section on service listing for API versions to refer to the public documentation.
    - Rewrote the section on entity addresses to refer to *sensors* instead of *connections*.
    - Rewrote the sections on roles and sources into a combined section that refers to account roles rather than USEF roles.
    - Deprecated the section on group notation.

v2.0-7 | 2022-05-05
"""""""""""""""""""

*API v2.0 is removed.*

v2.0-6 | 2022-04-26
"""""""""""""""""""

*API v2.0 is sunset.*

v2.0-5 | 2022-02-13
"""""""""""""""""""

*API v2.0 is deprecated.*

v2.0-4 | 2022-01-04
"""""""""""""""""""

- Updated entity addresses in documentation, according to the fm1 scheme.
- Changed the Introduction section:

    - Rewrote the subsection on entity addresses to refer users to where they can find the entity addresses of their sensors.
    - Rewrote the subsection on sensor identification (formerly known as asset identification) to place the fm1 scheme front and center.

- Fixed the categorisation of the *postMeterData*, *postPrognosis*, *postPriceData* and *postWeatherData* endpoints from the User category to the Data category.

v2.0-3 | 2021-06-07
"""""""""""""""""""

- Updated all entity addresses in documentation according to the fm0 scheme, preserving backwards compatibility.
- Introduced the fm1 scheme for entity addresses for connections, markets, weather sensors and sensors.

v2.0-2 | 2021-04-02
"""""""""""""""""""

- [**Breaking change**] Switched the interpretation of horizons to rolling horizons.
- [**Breaking change**] Deprecated the use of ISO 8601 repeating time intervals to denote rolling horizons.
- Introduced the "prior" field for *postMeterData*, *postPrognosis*, *postPriceData* and *postWeatherData* endpoints.
- Changed the Introduction section:

    - Rewrote the subsection on prognoses to explain the horizon and prior fields.

- Changed the Simulation section:

    - Rewrote relevant examples using horizon and prior fields.

v2.0-1 | 2021-02-19
"""""""""""""""""""

- Added REST endpoints for managing users: `/users/` (GET), `/user/<id>` (GET, PATCH) and `/user/<id>/password-reset` (PATCH).

v2.0-0 | 2020-11-14
"""""""""""""""""""

- Added REST endpoints for managing assets: `/assets/` (GET, POST) and `/asset/<id>` (GET, PATCH, DELETE).


v1.3-14 | 2022-05-05
""""""""""""""""""""

*API v1.3 is removed.*

v1.3-13 | 2022-04-26
""""""""""""""""""""

*API v1.3 is sunset.*

v1.3-12 | 2022-02-13
""""""""""""""""""""

*API v1.3 is deprecated.*

v1.3-11 | 2022-01-05
""""""""""""""""""""

*Affects all versions since v1.3*.

- Changed and extended the *postUdiEvent* endpoint:

    - The recording time of new schedules triggered by calling the endpoint is now the time at which the endpoint was called, rather than the datetime of the sent state of charge (SOC).
    - Introduced the "prior" field for the purpose of communicating an alternative recording time, thereby keeping support for simulations.
    - Introduced an optional "roundtrip_efficiency" field, for use in scheduling.

v1.3-10 | 2021-11-08
""""""""""""""""""""

*Affects all versions since v1.3*.

- Fixed the *getDeviceMessage* endpoint for cases in which there are multiple schedules available, by returning only the most recent one.

v1.3-9 | 2021-04-21
"""""""""""""""""""

*Affects all versions since v1.0*.

- Fixed regression by partially reverting the breaking change of v1.3-8: Re-instantiated automatic inference of horizons for Post requests for API versions below v2.0, but changed to inference policy: now inferring the data was recorded **right after each event** took place (leading to a zero horizon for each data point) rather than **after the last event** took place (which led to a different horizon for each data point); the latter had been the inference policy before v1.3-8.

v1.3-8 | 2020-04-02
"""""""""""""""""""

*Affects all versions since v1.0*.

- [**Breaking change**, partially reverted in v1.3-9] Deprecated the automatic inference of horizons for *postMeterData*, *postPrognosis*, *postPriceData* and *postWeatherData* endpoints for API versions below v2.0.

v1.3-7 | 2020-12-16
"""""""""""""""""""

*Affects all versions since v1.0*.

- Separated the dual purpose of the "horizon" field in the *getMeterData* and *getPrognosis* endpoints by introducing the "prior" field:

    - The "horizon" field in GET endpoints is now always interpreted as a rolling horizon, regardless of whether it is stated as an ISO 8601 repeating time interval.
    - The *getMeterData* and *getPrognosis* endpoints now accept an optional "prior" field to select only data recorded before a certain ISO 8601 timestamp (replacing the unintuitive usage of the horizon field for specifying a latest time of belief).

v1.3-6 | 2020-12-11
"""""""""""""""""""

*Affects all versions since v1.0*.

- The *getMeterData* and *getPrognosis* endpoints now return the INVALID_SOURCE status 400 response in case the optional "source" field is used and no relevant sources can be found.

v1.3-5 | 2020-10-29
"""""""""""""""""""

*Affects all versions since v1.0*.

- Endpoints to POST meter data will now check incoming data to see if the required asset's resolution is being used ― upsampling is done if possible.
  These endpoints can now return the REQUIRED_INFO_MISSING status 400 response.
- Endpoints to GET meter data will return data in the asset's resolution ― downsampling to the "resolution" field is done if possible.
- As they need to determine the asset, all of the mentioned POST and GET endpoints can now return the UNRECOGNIZED_ASSET status 400 response.

v1.3-4 | 2020-06-18
"""""""""""""""""""

- Improved support for use cases of the *getDeviceMessage* endpoint in which a longer duration, between posting UDI events and retrieving device messages based on those UDI events, is required; the default *time to live* of UDI event identifiers is prolonged from 500 seconds to 7 days, and can be set as a config variable (`FLEXMEASURES_PLANNING_TTL`)

v1.3-3 | 2020-06-07
"""""""""""""""""""

- Changed backend support (API specifications unaffected) for scheduling charging stations to scheduling Electric Vehicle Supply Equipment (EVSE), in accordance with the Open Charge Point Interface (OCPI).

v1.3-2 | 2020-03-11
"""""""""""""""""""

- Fixed example entity addresses in simulation section

v1.3-1 | 2020-02-08
"""""""""""""""""""

- Backend change: the default planning horizon can now be set in FlexMeasures's configuration (`FLEXMEASURES_PLANNING_HORIZON`)

v1.3-0 | 2020-01-28
"""""""""""""""""""

- Introduced new event type "soc-with-targets" to support scheduling charging stations (see extra example for the *postUdiEvent* endpoint)
- The *postUdiEvent* endpoint now triggers scheduling jobs to be set up (rather than scheduling directly triggered by the *getDeviceMessage* endpoint)
- The *getDeviceMessage* now queries the job queue and database for an available schedule

v1.2-6 | 2022-05-05
"""""""""""""""""""

*API v1.2 is removed.*

v1.2-5 | 2022-04-26
"""""""""""""""""""

*API v1.2 is sunset.*

v1.2-4 | 2022-02-13
"""""""""""""""""""

*API v1.2 is deprecated.*

v1.2-3 | 2020-01-28
"""""""""""""""""""

- Updated endpoint descriptions with additional possible status 400 responses:

    - INVALID_DOMAIN for invalid entity addresses
    - UNKNOWN_PRICES for infeasible schedules due to missing prices

v1.2-2 | 2018-10-08
"""""""""""""""""""

- Added a list of registered types of weather sensors to the Simulation section and *postWeatherData* endpoint
- Changed example for the *postPriceData* endpoint to reflect Korean situation

v1.2-1 | 2018-09-24
"""""""""""""""""""

- Added a local table of contents to the Simulation section
- Added a description of the *postPriceData* endpoint in the Simulation section
- Added a description of the *postWeatherData* endpoint in the Simulation section
- Revised the subsection about posting power data in the Simulation section
- Revised the entity address for UDI events to include the type of the event

i.e.

.. code-block:: json

    {
        "type": "PostUdiEventRequest",
        "event": "ea1.2021-01.io.flexmeasures.company:7:10:203:soc"
    }

rather than the erroneously double-keyed:

.. code-block:: json

    {
        "type": "PostUdiEventRequest",
        "event": "ea1.2021-01.io.flexmeasures.company:7:10:203",
        "type": "soc"
    }

v1.2-0 | 2018-09-08
"""""""""""""""""""

- Added a description of the *postUdiEvent* endpoint in the Prosumer and Simulation sections
- Added a description of the *getDeviceMessage* endpoint in the Prosumer and Simulation sections

v1.1-8 | 2022-05-05
"""""""""""""""""""

*API v1.1 is removed.*

v1.1-7 | 2022-04-26
"""""""""""""""""""

*API v1.1 is sunset.*

v1.1-6 | 2022-02-13
"""""""""""""""""""

*API v1.1 is deprecated.*

v1.1-5 | 2020-06-18
"""""""""""""""""""

- Fixed the *getConnection* endpoint where the returned list of connection names had been unnecessarily nested

v1.1-4 | 2020-03-11
"""""""""""""""""""

- Added support for posting daily and weekly prices for the *postPriceData* endpoint

v1.1-3 | 2018-09-08
"""""""""""""""""""

- Added the Simulation section:

    - Added information about setting up a new simulation
    - Added examples for calling the *postMeterData* endpoint
    - Added example for calling the *getPrognosis* endpoint

v1.1-2 | 2018-08-15
"""""""""""""""""""

- Added the *postPrognosis* endpoint
- Added the *postPriceData* endpoint
- Added a description of the *postPrognosis* endpoint in the Aggregator section
- Added a description of the *postPriceData* endpoint in the Aggregator and Supplier sections
- Added the *restoreData* endpoint for servers in play mode

v1.1-1 | 2018-08-06
"""""""""""""""""""

- Added the *getConnection* endpoint
- Added the *postWeatherData* endpoint
- Changed the Introduction section:

    - Added information about the sign of power values (production is negative)
    - Updated information about horizons (now anchored to the end of each time interval rather than to the start)
 
- Added an optional horizon to the *postMeterData* endpoint

v1.1-0 | 2018-07-15
"""""""""""""""""""

- Added the *getPrognosis* endpoint
- Changed the *getMeterData* endpoint to accept an optional resolution, source, and horizon
- Changed the Introduction section:

    - Added information about timeseries resolutions
    - Added information about sources
    - Updated information about horizons

- Added a description of the *getPrognosis* endpoint in the Supplier section

v1.0-4 | 2022-05-05
"""""""""""""""""""

*API v1.0 is removed.*

v1.0-3 | 2022-04-26
"""""""""""""""""""

*API v1.0 is sunset.*

v1.0-2 | 2022-02-13
"""""""""""""""""""

*API v1.0 is deprecated.*

v1.0-1 | 2018-07-10
"""""""""""""""""""

- Moved specifications to be part of the platform's Sphinx documentation:

    - Each API service is now documented in the docstring of its respective endpoint
    - Added sections listing all endpoints per version
    - Documentation includes specifications of **all** supported API versions (supported versions have a registered Flask blueprint)

v1.0-0 | 2018-07-10
"""""""""""""""""""

- Started change log
- Added Introduction section with notes regarding:

    - Authentication
    - Relevant roles for the API
    - Key notation
    - The addressing scheme for assets
    - Connection group notation
    - Timeseries notation
    - Prognosis notation
    - Units of timeseries data

- Added a description of the *getService* endpoint in the Introduction section
- Added a description of the *postMeterData* endpoint in the MDC section
- Added a description of the *getMeterData* endpoint in the Prosumer section


Endpoints supporting the FlexMeasures UI
""""""""""""""""""""""""""""""""""""""""

.. note:: The endpoints below are not part of the official API, and not meant for external UIs. They support the FlexMeasures UI, live under ``/api/ui``, and can change or disappear with any FlexMeasures version.

- September 22, 2026: The endpoints under ``/api/dev`` moved to ``/api/ui``: ``GET /api/ui/sensor/<id>``, with its ``/chart``, ``/chart_data`` and ``/chart_annotations``, and ``GET /api/ui/asset/<id>``. They are still served under ``/api/dev`` as well, until FlexMeasures v2.
- September 22, 2026: Added ``POST /api/ui/session/default-asset-view``, ``POST /api/ui/session/keep-legends-below-graphs``, ``POST /api/ui/session/status-page-tab``, ``POST /api/ui/session/status-page-child-jobs`` and ``POST /api/ui/session/automations-page-child-assets``, which store the current user's choices in the FlexMeasures UI in their session.
  The first two take over from ``POST /api/v3_0/assets/default_asset_view`` and ``POST /api/v3_0/assets/keep_legends_below_graphs``, which are no longer documented, but keep working in v3 of the API.
