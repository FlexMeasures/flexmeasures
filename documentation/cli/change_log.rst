.. _cli-changelog:

**************************
FlexMeasures CLI Changelog
**************************

since v1.3.0 | January xx, 2027
=================================

* Add ``flexmeasures db-ops enable-timescaledb`` to convert the ``timed_belief`` table into a compressed TimescaleDB hypertable (with ``--chunk-time-interval`` and ``--compress-after``), and ``flexmeasures db-ops disable-timescaledb`` to go back to a plain table. See :ref:`host-data-timescaledb`.
* ``flexmeasures delete beliefs`` names the given ``--source``, ``--start`` and ``--end`` in its prompt and its final message, and no longer deletes events that end after ``--end`` when another sensor has a finer resolution [see `PR #3124 <https://www.github.com/FlexMeasures/flexmeasures/pull/3124>`_].
* ``flexmeasures delete beliefs --asset`` no longer deletes the beliefs of child assets, unless ``--offspring`` is given. That option had no effect before, as child assets were always included [see `PR #3124 <https://www.github.com/FlexMeasures/flexmeasures/pull/3124>`_].
* ``flexmeasures edit transfer-parenthood`` refuses to give an asset itself or one of its descendants as its parent, instead of running forever.
* ``flexmeasures edit resample-data`` resamples by the sensor attribute ``cell-method``, like posted data: ``sum`` is split or summed, and ``maximum`` and ``minimum`` take the maximum or minimum when going to a coarser resolution. It refuses what the installed version of timely-beliefs does not support, without changing anything, and its integrity check also shows the total for ``sum`` [see `PR #3136 <https://www.github.com/FlexMeasures/flexmeasures/pull/3136>`_].
* ``flexmeasures edit resample-data`` with ``--from`` or ``--until`` deletes all original data that it resamples. It kept the original event that ``--from`` falls in and, when downsampling, the original events in the last step of the window, next to the resampled data [see `PR #2927 <https://www.github.com/FlexMeasures/flexmeasures/pull/2927>`_]
* ``flexmeasures edit resample-data`` refuses a ``--from`` or ``--until`` that falls within a new, coarser event, without changing anything, and names the nearest times that fit. It does the same for a window in which no whole number of new events fits, such as weeks in 10 days. It also resamples the data of all versions of a source, where it used to delete that of older versions, and no longer adds a second reading at ``--until`` when going to a resolution of zero [see `PR #3153 <https://www.github.com/FlexMeasures/flexmeasures/pull/3153>`_].
* ``flexmeasures add sensor`` checks the ``--attributes`` with a special meaning, such as ``cell-method``, as the API does. ``cell-method: point`` needs a resolution of zero, so ``flexmeasures add sensor`` and ``flexmeasures edit attribute`` refuse it on a sensor with another resolution, and ``flexmeasures edit resample-data`` does not give a sensor with ``cell-method: point`` another resolution. A sensor that already combined the two can be given a resolution of zero with ``flexmeasures edit resample-data --event-resolution PT0M``, which keeps each reading at the start of its event [see `PR #3144 <https://www.github.com/FlexMeasures/flexmeasures/pull/3144>`_].
* ``flexmeasures monitor automations`` also lists, under "Runs not dispatched", the active automations with a run that no runner dispatched for too long (``--not-dispatched-after-minutes``), once per outage, and reports a run whose jobs no worker started for too long (``--not-started-after-minutes``), naming the queues its jobs wait in [see `PR #3088 <https://www.github.com/FlexMeasures/flexmeasures/pull/3088>`_].
* ``flexmeasures roles add`` and ``flexmeasures roles remove`` change the roles of an inactive user, too. Adding a role to one reported success without adding it [see `PR #3166 <https://www.github.com/FlexMeasures/flexmeasures/pull/3166>`_].
* Add ``flexmeasures add connector`` to register a connector for an asset and print its one-time installation code, ``flexmeasures add connector-installation-code`` to hand out a new one, and ``flexmeasures delete connector`` to revoke a connector [see `PR #3104 <https://www.github.com/FlexMeasures/flexmeasures/pull/3104>`_].
* ``flexmeasures add sensor --event-resolution``, ``flexmeasures add report --resolution``, ``flexmeasures show beliefs --resolution`` and ``flexmeasures show chart --resolution`` tell calendar units (``P1D``, a day in the timezone of the sensor) from time (``PT24H``), and accept months and years, too. ``flexmeasures edit resample-data --event-resolution`` accepts such ISO 8601 durations next to an integer number of minutes [see `PR #3125 <https://www.github.com/FlexMeasures/flexmeasures/pull/3125>`_].
* ``flexmeasures users activate``, ``flexmeasures users deactivate``, ``flexmeasures users reset_access``, ``flexmeasures roles add`` and ``flexmeasures roles remove`` record the change in the audit log of the user and their organisation. ``flexmeasures users change_password`` already did so for the user, and now does for their organisation, too [see `PR #3167 <https://www.github.com/FlexMeasures/flexmeasures/pull/3167>`_].
* ``flexmeasures db-ops restore`` brings back time series data again, and leaves the database's record of its migrations (``alembic_version``) as it is. It warns if the dump was made at another database revision. ``flexmeasures db-ops dump`` refuses a database that stores its time series data with TimescaleDB, as restoring that dump would not bring the data back. Without ``pg_dump`` or ``pg_restore``, as in our Docker image, it and ``flexmeasures db-ops dump`` point to a way that works [see `PR #3168 <https://www.github.com/FlexMeasures/flexmeasures/pull/3168>`_].

since v1.2.1 | December 21, 2026
=================================

* ``flexmeasures jobs stats`` computes the utilisation ρ from the average number of busy workers (``ρ = Σ λ·Ws / m``), measures the average waiting time ``Wq`` on recently finished jobs rather than deriving it from the current queue length, and shows the jobs queued right now in a separate snapshot table, with the workers listening to each queue and an estimate of the time they need to clear these jobs; it also reads the jobs' timestamps from Redis in batches, which makes it several times faster on a busy queue [see `PR #3066 <https://www.github.com/FlexMeasures/flexmeasures/pull/3066>`_].

since v1.2.0 | December 18, 2026
=================================

**Automations**

* Add ``--depends-on`` and ``--allow-failure-of`` to ``flexmeasures add automation`` and ``flexmeasures edit automation`` (plus ``--no-dependencies`` on edit), to have an automation's runs wait for the latest runs of other automations due at or before their own scheduled time.
* Add ``--with-downstream`` to ``flexmeasures jobs run-automation``, to also run the automations that wait for it, each once the runs it waits for ended, for instance to re-run a chain after a backfill.
* Add ``--with-upstream`` to ``flexmeasures jobs run-automation``, to first run the automations it waits for, and ``--exclude`` to exclude one of them, along with what can only be reached through it.
* Add ``flexmeasures jobs run-automations --max-catchup <minutes>`` to skip missed runs scheduled longer ago than that, and older runs a runner left before queueing any job, rather than catching them up (except for critical automations); each is recorded as a skipped run, and its automation resumes on its next scheduled run. ``flexmeasures jobs run-automations`` now names each run by its time in the automation's timezone.
* Add ``flexmeasures monitor automations`` to email a digest of the automation runs that failed since the last check: runs whose execution failed, which have been executing for too long (``--stuck-after-minutes``), or whose dispatch failed for good. Each run is reported once, and repeated failures are collapsed per automation. Each user subscribed to an asset's organisation (see the main changelog) also receives a digest, holding only the failed automations of the organisations they subscribed to that they can see, and only the failures they can do something about, and ``--notify-users/--no-notify-users``, on by default, switches these per-user digests for one run, without changing anyone's subscription.
* Add ``flexmeasures add automation --unmonitored`` and ``flexmeasures edit automation --monitored/--unmonitored`` to keep an automation's failed runs out of ``flexmeasures monitor automations``, or to report them again. ``flexmeasures show automations`` shows whether each automation is monitored.
* Add ``--max-job-retries``, ``--job-retry-delay``, ``--max-dispatch-attempts`` and ``--dispatch-retry-delay`` to ``flexmeasures add automation`` and ``flexmeasures edit automation``, to retry an automation's failed jobs and set how its runs are queued again (for a plugin's type, each only if the plugin declares that safe); on edit, ``default`` restores a setting's default. ``flexmeasures show automations --id`` describes both, and ``flexmeasures jobs run-automations`` says which runs it retried, and how many of a run's jobs an earlier attempt already queued [see `PR #2958 <https://www.github.com/FlexMeasures/flexmeasures/pull/2958>`_ and `PR #3033 <https://www.github.com/FlexMeasures/flexmeasures/pull/3033>`_]
* ``flexmeasures edit automation`` gets ``--parameters``, ``--data-generator``, ``--config`` and ``--source``, to change what an automation computes, and ``--run-as`` to change the user it runs as; it refuses such an edit when that user could not run the automation, naming ``--run-as`` [see `PR #2779 <https://www.github.com/FlexMeasures/flexmeasures/pull/2779>`_]
* ``flexmeasures show automations`` says which user each automation runs as, and ``flexmeasures jobs run-automation`` names ``--run-as`` when that user may not run it [see `PR #2779 <https://www.github.com/FlexMeasures/flexmeasures/pull/2779>`_]
* ``flexmeasures show automations`` gets a *Status* column saying whether each automation's runs can start and work, or why they are refused or failing, with the full message when showing one automation [see `PR #2943 <https://www.github.com/FlexMeasures/flexmeasures/pull/2943>`_]
* ``flexmeasures jobs run-automations`` also deletes, once an hour, the records of automation runs older than the ``FLEXMEASURES_AUTOMATION_DBLOGS_TTL`` setting allows.

**Jobs**

* Add ``--direct-run`` to ``flexmeasures jobs run-job``, to perform a job in the CLI process (for debugging), without a worker, timeout or failure callback, leaving the job's status and registries and the jobs that depend on it as they were, while whatever the job saves is still saved. For a job of an automation, a new run on demand of that automation, marked as a direct run of the original run and job, records the direct run's start and outcome, while the original run is left as it was; the new run is not dispatched, and pages nobody when it fails [see `PR #1927 <https://www.github.com/FlexMeasures/flexmeasures/pull/1927>`_]

**Sensor data**

* ``flexmeasures show beliefs`` labels the time axis of its plot in the timezone given with ``--timezone``, or else in that of the first sensor with data, instead of in UTC, so ``--timezone`` no longer warns when it is given without ``--to-file``.

**Tutorials**

* ``flexmeasures add toy-account --kind reporter --shell-vars`` also prints the IDs of the three process cost sensors and of the ``ProfitOrLossReporter``'s data source (``FM_TOY_PROCESS_INFLEXIBLE_COST_SENSOR_ID`` and its two siblings, and ``FM_TOY_PROFIT_OR_LOSS_REPORTER_SOURCE_ID``), so the reporter tutorial needs no IDs that depend on what was made before.


since v1.1.2 | November 23, 2026
=================================

* ``flexmeasures add user`` refuses a password shorter than ``SECURITY_PASSWORD_LENGTH_MIN``, which is now 12 characters by default.
* ``flexmeasures add asset --parent-asset``, ``flexmeasures edit transfer-parenthood`` and ``flexmeasures edit transfer-ownership`` warn when an asset ends up under a parent asset of another organisation (or a public asset under an organisation's asset). They go ahead, as the CLI is not held to the permissions that the API and UI require for this.
* ``flexmeasures delete sensor`` no longer fails for every sensor when one automation on the server cannot be resolved; it logs a warning and skips that automation.

The first two changes also ship in v1.0.3.

since v1.1.0 | November 05, 2026
=================================

**Automations**

* ``flexmeasures add automation`` takes ``--critical`` to mark an automation as critical to your organisation, and ``flexmeasures edit automation`` takes ``--critical/--not-critical`` to change that afterwards. A failed run of a critical automation is reported to the server's critical-automation-failure hooks; nothing else about the automation changes.

* Add ``flexmeasures add automation``, ``flexmeasures edit automation`` and ``flexmeasures delete automation`` to manage automations (recurring tasks on an asset, with ``--type forecasting``, ``--type scheduling`` or ``--type reporting`` saying which task to automate). Each automation carries its own IANA timezone (``--timezone``), in which its cron expression is interpreted.
* Add ``flexmeasures show automations`` to list all automations, including inactive ones, with the IDs which the edit, delete and run commands expect, and ``flexmeasures show automations --id <id>`` to show one automation in detail: its recurrence in words, timezone, cursor, data generator, parameters and the sensors it reads from and writes to.
* Add ``flexmeasures jobs run-automations`` to queue jobs for all automations that are due to run this minute from standard five-field cron expressions; run this command once per minute. Each scheduled run is claimed and recorded durably, so its jobs are queued exactly once even when several runners overlap, and a forecast or schedule run whose queueing did not finish is retried, resuming from its stored plan with the job IDs it already queued. Another runner only takes over a run once the claim lease of the runner holding it has expired. Runs missed while the runner was down are caught up once, with several missed forecast runs coalesced into the latest useful forecast, and a run at a skipped or repeated daylight-saving-time hour happens exactly once. The command reports the run and attempt it is working on, and records each attempt's owner, outcome and error.
* Add ``flexmeasures jobs run-automation --automation <id>`` to queue the jobs for a single run of one automation, now, on top of its recurring runs. This leaves the automation's cursor alone, so its next recurring run still happens as scheduled, and inactive automations can be run this way, too.
* ``flexmeasures add automation`` refuses a fixed ``start``, ``end`` or ``prior`` in the parameters of any automation, as every run would share that moment. The parameters take ``start-offset`` and ``end-offset`` instead, or either one with a ``duration``, applied to the time each run was due, on the automation's own clock, and so do the new ``--start-offset`` and ``--end-offset`` options, next to ``--duration``.
* ``flexmeasures add report`` saves the reporter's config on its data source by default. As a report then records under a new source, anything referring to its old source by ID should be pointed at the new one after the first run. Pass ``--no-save-config`` to leave the config out and keep recording under the old source; ``--save-config`` is still accepted.
* ``flexmeasures add report`` saves all of a report's outputs or none of them, where each output used to be committed on its own, and says for each output how many beliefs it saved. ``flexmeasures add forecasts`` saves the forecasts of a forecaster that a plugin registers, which used to be dropped while the command reported them as created.
* Add ``flexmeasures add report --as-job`` and the ``reporting`` worker queue for asynchronous one-off reports.
* Add ``flexmeasures show report-templates`` to list prepared report templates, or print one in full (with ``--name``).
* Add a ``--template`` option to ``flexmeasures add report`` and ``flexmeasures add automation`` (type ``reporting``), to start from a prepared report template (any ``--config``/``--parameters`` files and other options override it).
* ``flexmeasures add automation --type scheduling`` refuses a flex config field which fixes a moment in time, such as ``soc-at-start`` or a ``soc-targets`` entry with a ``datetime``, naming the field, as such a value would be stale on the next run.
* ``flexmeasures edit automation`` counts up the automation's schedule revision whenever it rebases the cursor (on a changed cron string or timezone, or on reactivation), which keeps the durable runs of the old and the new schedule apart.
* ``flexmeasures delete sensor`` now warns which automations read from or write to a sensor before it is deleted, as an automation refers to its sensors by ID and would fail on its next run.

**Data sources and sensor data**

* Add ``flexmeasures jobs check-source-references`` to list waiting jobs, including reporting jobs, that refer to a data source which no longer exists, or which the database upgrade to v1.1 will merge into an identical one. Run it before upgrading, so that you can wait for the jobs it lists or cancel them yourself, and again after. It is expected to be dropped again in v1.2, as from v1.1 the database refuses duplicate data sources.
* Fix ``flexmeasures show beliefs --timezone``, which used the timezone of the first sensor instead of the given one. By default, the CSV file now has its timestamps in the timezone of the first sensor with data, with a UTC offset, where it used to have them in UTC without an offset. An unknown timezone name is now refused, and the option warns when it is given without ``--to-file``, as the terminal plot shows UTC.

**Plans and rate limits**

* Add ``flexmeasures edit reset-rate-limit --account <id>`` to reset an organisation's rate limits, so that its requests are accepted again straight away. Pass ``--limit trigger`` or ``--limit default`` to reset only one of them.
* ``flexmeasures show account`` now displays the organisation's plan and its effective default API and trigger rate limits, including server defaults.
* ``flexmeasures add plan`` and ``flexmeasures edit plan`` refuse a rate limit which holds several limits (separated by semicolons), as each rate limit is now one limit.
* Remove the ``--rate-limit-key`` option from ``flexmeasures add plan`` and ``flexmeasures edit plan`` (including ``--clear rate-limit-key``), and its column from ``flexmeasures show plans``, as triggers are now always counted per organisation.

**Reporting and forecasting**

* Add ``flexmeasures add report --as-job`` and the ``reporting`` worker queue for asynchronous one-off reports.
* Add ``flexmeasures add forecasts --dry-run`` to compute a forecast and see what it would record, without saving anything to the database. It cannot be combined with ``--as-job``.
* ``flexmeasures add report`` saves the reporter's config on its data source by default. As a report then records under a new source, anything referring to its old source by ID should be pointed at the new one after the first run. Pass ``--no-save-config`` to leave the config out and keep recording under the old source; ``--save-config`` is still accepted.
* ``flexmeasures add report`` saves all of a report's outputs or none of them, where each output used to be committed on its own, and says for each output how many beliefs it computed and how many of those it recorded.
* ``flexmeasures add forecasts`` saves the forecasts of a forecaster that a plugin registers, which used to be dropped while the command reported them as created.
* ``flexmeasures add forecasts`` no longer fails when it runs again from the same ``--from-date``, and says how many of the forecast beliefs it computed were new and saved.
* ``flexmeasures add forecasts`` no longer keeps every trained model as a file; pass ``--model-save-dir`` to keep them.

**Scheduling**

* ``flexmeasures add schedule`` says how many beliefs it computed and how many of those it recorded, so that a rerun which only repeats what is on record no longer reads as storing a new schedule.
* Fix ``flexmeasures add schedule --dry-run`` saving a schedule when combined with ``--as-job``: the combination is now rejected, and a dry run reports the beliefs and events it would have saved.

**Assets**

* ``flexmeasures delete asset`` now records the deletion in the asset's audit log, notes the membership changes it makes in the audit logs of device groups, and removes the asset from the graphs of other assets, as deleting an asset through the API or the UI does.

since v1.0.1 | September 9, 2026
=================================

* ``flexmeasures jobs run-job`` now performs the job exactly once (it used to perform it a second time, outside the job timeout, repeating any side effects), on the queue the job belongs to, so that the queue's own exception handler records why a job failed and the job's registries are updated on that queue.

since v1.0.0 | August 25, 2026
=================================

* ``flexmeasures add user --roles`` now parses comma-separated role lists and accepts repeated ``--roles`` options.
* ``flexmeasures db upgrade`` now runs ``VACUUM ANALYZE`` after upgrading (refreshing the query planner's statistics); opt out with ``--no-vacuum``.
* Add ``flexmeasures add plan``, ``flexmeasures show plans`` and ``flexmeasures edit plan``, to manage the rate limits and quotas which apply to the accounts on a plan.
* Add ``flexmeasures edit secret`` to store an encrypted secret on an account or asset.
* Add ``flexmeasures delete secret`` to remove an encrypted secret from an account or asset.
* ``flexmeasures show data-sources`` now shows the account a data source belongs to, and lists the sensors holding data recorded by a single source with ``--show-sensors``.

since v0.33.0 | June 01, 2026
=================================

* Add ``flexmeasures jobs inspect-job`` to show the job status and metadata information.

since v0.31.1 | March 6, 2026
=================================

* Fix CLI command ``flexmeasures add forecasts`` in exchange for less detailed type annotations on various CLI options (visible when using the ``--help`` flag).

since v0.31.0 | February 28, 2026
=================================

* Fix ``delete-beliefs`` CLI command ignoring the ``--source`` filter during deletion, preventing unintended removal of beliefs from other sources.
* Allow ``flexmeasures add schedule`` to create schedules with only information known prior to some time using the ``prior`` option.
* New ``--dry-run`` flag for ``flexmeasures add schedule`` to avoid saving anything (printing out the results instead).
* Streamlines option names for ``flexmeasures add forecasts`` with API usage (preserving backwards compatibility).
* Return validation errors instead of database errors for fields that map to database objects.
* Mutate job state when running ``flexmeasures jobs run-job <job ID>``, including updating metadata and moving between registries
* Rename ``flexmeasures add sources`` to ``flexmeasures add sources-for-generators`` to better reflect its purpose.
* Add ``flexmeasures jobs stats``, which shows queueing statistics to help evaluate the health of the queueing system.

since v0.30.3 | January 12, 2026
=================================

* Fix ``delete-beliefs`` CLI command ignoring the ``--source`` filter during deletion, preventing unintended removal of beliefs from other sources.

since v0.30.0 | December 02, 2025
=================================

* Major overhaul of ``flexmeasures add forecasts`` (use the ``--help`` option to learn more).
* Fix the interpretation of ``--start-offset`` and ``--end-offset`` options in ``flexmeasures add report``, which was not using the correct time at which the command was run; instead, that time was off by and offset corresponding to the offset between the ``FLEXMEASURES_TIMEZONE`` config setting and :abbr:`UTC (Coordinated Universal Time)`).
* Add `--force` option to ``flexmeasures delete beliefs`` 
* The ``flexmeasures delete beliefs``, ``flexmeasures delete nan-beliefs`` and ``flexmeasures delete unchanged-beliefs`` CLI commands now support limiting the action to a given set of data sources.
* Allow asset-level scheduling in ``flexmeasures add schedule`` using the ``--asset`` option.
* Allow modifying asset trees with the CLI using ``flexmeasures edit transfer-parenthood``.
* ``flexmeasures show asset`` will now also display the flex model. 

since v0.29.0 | October 14, 2025
=================================
* Include finished and canceled jobs in the overview printed by the CLI command ``flexmeasures jobs show-queues``.
* The ``flexmeasures delete unchanged-beliefs`` CLI command now supports limiting the action to a given period.

since v0.28.0 | September 10, 2025
==================================
* Removed command ``flexmeasures db-ops save`` and ``flexmeasures db-ops load`` for folder&file - base backup management.

since v0.27.0 | July 20, 2025
=================================
* Add ``flexmeasures show assets`` CLI command for listing public assets and option ``--account <account-id>`` to list assets owned by a specific account.

since v0.26.0 | June 03, 2025
=================================
* Switch to ``flexmeasures jobs save-last`` CLI command for saving the last n canceled/deferred/failed/finished/scheduled/started jobs (from the scheduling queue, by default).
* Add ``flexmeasures show assets`` CLI command for listing public assets and option ``--account <account-id>`` to list assets owned by a specific account.

since v0.25.0 | April 01, 2025
=================================
* Report parameters set using ``flexmeasures add report --parameters`` can use any argument supported by ``Sensor.search_beliefs`` to allow more control over input for the report.
* Add ``flexmeasures jobs save-last-failed`` (since v0.26: ``flexmeasures jobs save-last``) CLI command for saving the last n failed jobs (from the scheduling queue, by default).
* Add ``flexmeasures jobs delete-queue`` CLI command for deleting an obsolete queue.

since v0.24.0 | January 6, 2025
=================================
* ``flexmeasures show beliefs`` shows datetime values on x-axis labels.
* ``flexmeasures add sensor`` no longer requires the ``capacity_in_mw`` attribute to be set for power sensors.

since v0.22.0 | June 29, 2024
=================================
* Add ``--resolution`` option to ``flexmeasures show chart`` to produce charts in different time resolutions.

since v0.21.0 | April 16, 2024
=================================
* Include started, deferred and scheduled jobs in the overview printed by the CLI command ``flexmeasures jobs show-queues``.

since v.0.20.0 | March 26, 2024
=================================
* Add command ``flexmeasures edit transfer-ownership`` to transfer the ownership of an asset and its children.
* Add ``--offspring`` option to ``flexmeasures delete beliefs`` command, allowing to delete beliefs of children, as well.
* Add support for providing a sensor definition to the ``--site-power-capacity``, ``--site-consumption-capacity`` and ``--site-production-capacity`` options of the ``flexmeasures add schedule for-storage`` command.

since v0.19.1 | February 26, 2024
=======================================
* Fix support for providing a sensor definition to the ``--storage-power-capacity`` option of the ``flexmeasures add schedule for-storage`` command.

since v0.19.0 | February 18, 2024
=======================================
* Enable the use of QuantityOrSensor fields for the ``flexmeasures add schedule for-storage`` CLI command:

    * ``charging-efficiency``
    * ``discharging-efficiency``
    * ``soc-gain``
    * ``soc-usage``
    * ``power-capacity``
    * ``production-capacity``
    * ``consumption-capacity``
    * ``storage-efficiency``

* Streamline CLI option naming by favoring ``--<entity>`` over ``--<entity>-id``. This affects the following options:

    * ``--account-id`` -> ``--account``
    * ``--asset-id`` -> ``--asset``
    * ``--asset-type-id`` -> ``--asset-type``
    * ``--sensor-id`` -> ``--sensor``
    * ``--source-id`` -> ``--source``
    * ``--user-id`` -> ``--user``

since v0.18.1 | January 15, 2024
=======================================
* Fix the validation of the option ``--parent-asset`` of command ``flexmeasures add asset``.

since v0.17.0 | November 8, 2023
=======================================
* Add ``--consultancy`` option to ``flexmeasures add account`` to create a consultancy relationship with another account.

since v0.16.0 | September 29, 2023
=======================================
* Add command ``flexmeasures add sources`` to add the base `DataSources` for the `DataGenerators`.
* Add command ``flexmeasures show chart`` to export sensor and asset charts in PNG or SVG formats.
* Add ``--kind reporter`` option to ``flexmeasures add toy-account`` to create the asset and sensors for the reporter tutorial.
* Add ``--id`` option to ``flexmeasures show data-sources`` to show just one ``DataSource``.
* Add ``--show-attributes`` flag to ``flexmeasures show data-sources`` to select whether to show the attributes field or not.

since v0.15.0 | August 9, 2023
================================
* Allow deleting multiple sensors with a single call to ``flexmeasures delete sensor`` by passing the ``--id`` option multiple times.
* Add ``flexmeasures add schedule`` to create a new process schedule for a given power sensor. Make sure to use the ``--scheduler ProcessScheduler`` option to use the in-built process scheduler.
* Add support for describing ``config`` and ``parameters`` in YAML for the command ``flexmeasures add report``, editable in user's code editor using the flags ``--edit-config`` or ``--edit-parameters``.
* Add ``--kind process`` option to create the asset and sensors for the ``ProcessScheduler`` tutorial.

since v0.14.1 | June 20, 2023
=================================
* Avoid saving any :abbr:`NaN (not a number)` values to the database, when calling ``flexmeasures add report``.
* Fix defaults for the ``--start-offset`` and ``--end-offset` options to ``flexmeasures add report``, which weren't being interpreted in the local timezone of the reporting sensor.

since v0.14.0 | June 15, 2023
=================================
* Allow setting a storage efficiency using the new ``--storage-efficiency`` option to the ``flexmeasures add schedule for-storage`` CLI command.
* Add CLI command ``flexmeasures add report`` to calculate a custom report from sensor data and save the results to the database, with the option to export them to a CSV or Excel file.
* Add CLI command ``flexmeasures show reporters`` to list available reporters, including any defined in registered plugins.
* Add CLI command ``flexmeasures show schedulers`` to list available schedulers, including any defined in registered plugins.
* Make ``--account-id`` optional in ``flexmeasures add asset`` to support creating public assets, which are available to all users.

since v0.13.0 | May 1, 2023
=================================
* Add ``flexmeasures add source`` CLI command for adding a new data source.
* Add ``--inflexible-device-sensor`` option to ``flexmeasures add schedule``.

since v0.12.0 | January 04, 2023
=================================
* Add ``--resolution``, ``--timezone`` and ``--to-file`` options to ``flexmeasures show beliefs``, to show beliefs data in a custom resolution and/or timezone, and also to save shown beliefs data to a CSV file.
* Add options to ``flexmeasures add beliefs`` to 1) read CSV data with timezone naive datetimes (use ``--timezone`` to localize the data), 2) read CSV data with datetime/timedelta units (use ``--unit datetime`` or ``--unit timedelta``, 3) remove rows with NaN values, and 4) add filter to read-in data by matching values in specific columns (use ``--filter-column`` and ``--filter-value`` together).
* Fix ``flexmeasures db-ops dump`` and ``flexmeasures db-ops restore`` incorrectly reporting a success when `pg_dump` and `pg_restore` are not installed.
* Add ``flexmeasures monitor last-seen``. 
* Rename ``flexmeasures monitor tasks`` to ``flexmeasures monitor last-run``. 
* Rename ``flexmeasures add schedule`` to ``flexmeasures add schedule for-storage`` (in expectation of more scheduling commands, based on in-built flex models). 


since v0.11.0 | August 28, 2022
===============================
* Add ``flexmeasures jobs show-queues`` to show contents of computation job queues.
* ``--name`` parameter in ``flexmeasures jobs run-worker`` is now optional.
* Add ``--custom-message`` param to ``flexmeasures monitor tasks``.
* Rename ``-optimization-context-id`` to ``--consumption-price-sensor`` in ``flexmeasures add schedule``, and added ``--production-price-sensor``.


since v0.9.0 | March 25, 2022
==============================

* Add CLI commands for showing data ``flexmeasures show accounts``, ``flexmeasures show account``, ``flexmeasures show roles``, ``flexmeasures show asset-types``, ``flexmeasures show asset``, ``flexmeasures show data-sources``, and ``flexmeasures show beliefs``.
* Add ``flexmeasures db-ops resample-data`` CLI command to resample sensor data to a different resolution.
* Add ``flexmeasures edit attribute`` CLI command to edit/add an attribute on an asset or sensor.
* Add ``flexmeasures add toy-account`` for tutorials and trying things.
* Add ``flexmeasures add schedule`` to create a new schedule for a given power sensor.
* Add ``flexmeasures delete asset`` to delete an asset (including its sensors and data).
* Rename ``flexmeasures add structure`` to ``flexmeasures add initial-structure``. 


since v0.8.0 | January 26, 2022
===============================

* Add ``flexmeasures add sensor``, ``flexmeasures add asset-type``, ```flexmeasures add beliefs``. These were previously experimental features (under the `dev-add` command group).
* ``flexmeasures add asset`` now directly creates an asset in the new data model.
* Add ``flexmeasures delete sensor``, ``flexmeasures delete nan-beliefs`` and ``flexmeasures delete unchanged-beliefs``. 


since v0.6.0 | April 2, 2021
============================

* Add ``flexmeasures add account``, ``flexmeasures delete account``, and the ``--account-id`` param to ``flexmeasures add user``.


since v0.4.0 | April 2, 2021
============================

* Add the ``dev-add`` command group for experimental features around the upcoming data model refactoring.


since v0.3.0 | April 2, 2021
============================

* Refactor CLI into the main groups ``add``, ``delete``, ``jobs`` and ``db-ops``
* Add ``flexmeasures add asset``,  ``flexmeasures add user`` and ``flexmeasures add weather-sensor``
* Split the ``populate-db`` command into ``flexmeasures add structure`` and ``flexmeasures add forecasts``
