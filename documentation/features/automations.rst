.. _automations:

Automations
============

An **automation** is a recurring task defined on an asset.
An automation computes forecasts, schedules or reports.
Plugins can register additional types, such as data ingestion, with their own data generators, validation schemas and worker queues.
See :ref:`plugin_automation_types` for the plugin contract.

On each run, the automation queues jobs (so make sure a worker is processing the ``forecasting``, ``scheduling`` or ``reporting`` queue, whichever the automation needs, see :ref:`redis-queue`).
The parameters of the task were stored when the automation was created, and validated with the same schema that the CLI and API use.
Timing parameters are resolved on each run — for instance, the forecast or schedule start defaults to the time the automation runs, so each run produces fresh results (see :ref:`automation_timing`).

Creating an automation
----------------------

In the UI, the *New automation* button on the asset's *Automations* page opens a form for a new automation on that asset.
It asks for the same things as the CLI below: a name, the type, the recurrence and its timezone, the task's parameters, and either an existing data source to reuse or the data generator and its configuration.
The type starts as that of the tab in front, so the button on the *Reporting* tab starts a report.
Closing the form keeps what was typed into it, and the button opens that draft again, until *Clear form* empties it or the automation is created.
The draft also outlasts a reload or a visit to another page, for as long as the browser tab stays open, except for a picked data source.
A report can also start from one of the :ref:`report_templates`, which leaves only its sensors and a few values to fill in.

.. image:: https://github.com/FlexMeasures/screenshots/raw/main/screenshot_automation_new.png
    :align: center
..    :scale: 40%

|

Here is how you create an automation in the CLI, asking for daily (at 6 AM) forecasts of sensor 12:

.. code-block:: bash

    flexmeasures add automation --asset 3 --name "Daily PV forecasts" --type forecasting \
        --cron "0 6 * * *" --timezone Europe/Amsterdam --sensor 12

``--type`` says which registered task to automate and defaults to ``forecasting``.
Built-in types are ``forecasting``, ``scheduling`` and ``reporting``; plugin types use the identifiers registered by the plugin.
The remaining options are the ones the task itself needs: a forecast automation accepts everything `flexmeasures add forecast` accepts, such as ``--forecaster`` to pick the forecaster and ``--config`` to configure it (see :ref:`forecasting`).
The forecaster and its configuration are stored on a data source, so you can also pass ``--source`` to reuse the data source of an existing forecaster, in which case ``--forecaster`` and ``--config`` (and the individual configuration options) are not needed — the data source already determines them.
That data source is required while the automation exists, so it cannot be deleted until the automation is removed.

The API takes the same choice as the ``source`` field of `[POST] /assets/(id)/automations <../api/v3_0.html#post--api-v3_0-assets-id-automations>`_, which cannot be combined with ``data-generator`` or ``config``.
In the UI, the asset's *Automations* page searches the data sources you may work with, by id, by name and by data generator class, and shows the configuration the picked one stores before you create the automation.

.. image:: https://github.com/FlexMeasures/screenshots/raw/main/screenshot_automation_source_search.png
    :align: center
..    :scale: 40%

|

A data source is yours to work with when it belongs to your organisation, or when an automation you may read already computes under it, which is how a source becomes yours before it has recorded anything.
Those are the sources you may name, and the only ones whose stored configuration you are shown.
Reading a data source is allowed more widely: one that has recorded data on a sensor you may read answers the question of what computed a number you can see.
A source you reach only that way hands over no configuration, because a data generator's configuration names the sensors it runs on, which may be sensors you cannot see at all.
Reusing a source means the results of both automations are recorded under it, so they share one lineage of data.
A schedule automation cannot name a data source, because it works its own out on every run, as described under `Automating schedules`_.

The recurrence is defined by a standard five-field cron string (minute, hour, day of month, month, and day of week), which defaults to ``"0 0 * * *"`` (daily at midnight).
It is interpreted in the automation's IANA timezone.
If ``--timezone`` is omitted, the current ``FLEXMEASURES_TIMEZONE`` value is copied to the automation.
Changing that configuration later does not change existing automations.
Cron aliases and optional seconds or year fields are not supported.

Automations are active by default (use ``--inactive`` to create them in deactivated state).
Use ``flexmeasures edit automation`` to rename, re-schedule (``--cron``), change the timezone, activate or deactivate an automation, and ``flexmeasures delete automation`` to remove one.
These changes are recorded in the asset's audit log.

.. _automation_edit:

Editing what an automation computes
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

An automation's parameters, and its data generator and configuration, can be changed afterwards, too:
with ``--parameters``, ``--data-generator``, ``--config`` and ``--source`` on ``flexmeasures edit automation``,
with the same fields on `[PATCH] /assets/(id)/automations/(automation-id) <../api/v3_0.html#patch--api-v3_0-assets-id-automations-automation-id>`_,
and with the parameters and config fields of the *Edit* form on the asset's *Automations* page.
They are checked as on creation, including whether you may use the sensors they name.

A new configuration does not change the data source the automation records under.
It moves the automation to the data source storing that configuration, which is looked up or created as on creation,
and leaves the old data source as it is:
other automations may compute under it, and what it recorded was computed with its configuration.
For example, a forecast automation on data source 120 whose ``train-period`` changes moves to another source, say 121,
so that forecasts made before and after the change can be told apart.
Leaving out ``--data-generator`` or ``--config`` keeps the current one,
and ``--source`` moves the automation to an existing data source instead, under the same rules as on creation.
A schedule automation accepts new parameters only, as its data source follows from the asset (see `Automating schedules`_).

A new configuration replaces the current one as a whole, so it has to repeat any setting to keep.

Every run of an automation checks the access of the user it runs as, who is its creator at first.
The *Edit* form says who that is (*Runs as*), and so do the API (``runs-as``) and ``flexmeasures show automations``.
An edit through the API or the UI leaves that user as it is, so the sensors it names have to pass the access checks of both the editor and that user:
this way, nobody can point the automation at sensors that only they may use, while its runs are checked against someone else.
To have the automation run as you from then on, tick *Run as me* in the *Edit* form, or send ``run-as-me`` with the PATCH request;
the sensors are then checked against your access only, and the switch is written to the asset's audit log.
Use this to take over an automation whose runs are refused, for instance because that user's account was deactivated, or they no longer have access to one of its sensors.

Admins, the account admins of the asset's organisation and its consultants can also hand the automation to someone else, for instance before a colleague leaves:
pick that user under *Run as someone else* in the *Edit* form, which lists the users of the asset's organisation, or send their ID as ``run-as`` with the PATCH request.
The change is refused when that user could not run the automation, as every run would then be refused, and it is written to the asset's audit log, naming both users.
Other users who manage the automation can only take it over themselves.

An automation set up through the CLI runs as nobody, as the CLI is trusted, so its runs check nobody's access.
An edit of it through the API or the UI is checked against the editor's access only, and its runs stay unchecked, unless the editor takes it over.
An edit through the CLI is not checked against anyone's access either,
but an edit of what the automation computes is refused when the user it runs as could not run it, as every run would then be refused, and other edits warn about this;
``flexmeasures edit automation --run-as <user ID>`` picks another user to run it as, and is refused, too, when that user could not run it.

Runs before and after such a change are kept apart by a new revision, while the cursor (see :ref:`automation_cursor`) stays where it was, as which runs are due has not changed.
A run planned before the change, including one being retried and the jobs it already queued, still computes with the parameters and the data source it was planned with.
It is checked against the user the automation runs as by the time it runs, though,
so after a switch with *Run as me*, a run planned before it fails if it involves a sensor that only its old definition named, and that you may not use.

For forecast automations, the sensor on which forecasts are saved (``sensor-to-save``, falling back to ``sensor``) must belong to the automation's asset or one of its descendants.
This relationship is checked both when the automation is created and immediately before each run.

.. _automation_timing:

Timing each run
---------------

An automation runs again and again, so its parameters cannot pin a moment in time:
a fixed ``start`` or ``end`` would have every run compute the same period,
and a fixed ``prior`` would have every run ignore the data recorded since then.
All three are refused when the automation is created, whatever its type.
A forecast automation can still fix ``train-start``, where its training data begins, which is part of the forecaster's configuration.

Instead, say how the period a run covers relates to that run, with two of these fields:

- ``start-offset``: where the period starts, as an offset chain (see below);
- ``end-offset``: where the period ends, as an offset chain;
- ``duration``: how long the period lasts, as an ISO 8601 duration.

On the command line, ``--start-offset``, ``--end-offset`` and ``--duration`` set the same fields, so no parameters file is needed for them.

An offset chain is a comma-separated list of steps, applied from left to right.
Each step is a `Pandas offset alias <https://pandas.pydata.org/pandas-docs/stable/user_guide/timeseries.html#offset-aliases>`_,
optionally preceded by a count and a sign, or one of two steps FlexMeasures adds.
These are the ones most useful for automations, applied to a run due on Friday 27 March 2026 at noon:

==========  =====================================================================  =================================
Step        Moves to                                                               Example result
==========  =====================================================================  =================================
``DB``      the beginning of the day (FlexMeasures)                                27 March, 00:00
``HB``      the beginning of the hour (FlexMeasures)                               27 March, 12:00
``min``     minutes later, or earlier with a minus sign                            ``-30min``: 27 March, 11:30
``h``       hours later or earlier                                                 ``-2h``: 27 March, 10:00
``D``       days later or earlier, of 24 hours each                                ``1D``: 28 March, 12:00
``B``       business days later or earlier                                         ``1B``: 30 March, 12:00
``W``       the next Sunday, so use ``7D`` for a week                              ``1W``: 29 March, 12:00
``MS``      the start of the next month, or of this one with ``-1MS``              ``-1MS``: 1 March, 12:00
``ME``      the end of this month                                                  ``ME``: 31 March, 12:00
``QS``      the start of the next quarter                                          ``QS``: 1 April, 12:00
``YS``      the start of the next year                                             ``YS``: 1 January 2027, 12:00
==========  =====================================================================  =================================

Steps that move to a boundary, such as ``MS``, keep the time of day, so follow them with ``DB`` to start at midnight: ``-1MS,DB`` is the start of the current month.
Older aliases such as ``H``, ``M`` and ``T`` still work, but Pandas warns that they will be removed; use ``h``, ``ME`` and ``min`` instead.

The offsets apply to the time the run was due, on the automation's own clock, the one its cron string is read in.
For instance, an automation due every day at noon, with ``start-offset: "1D,DB"`` and ``duration: "P1D"``, covers the whole of the next day.
A run that only happens after midnight, because the runner was delayed, still covers the day after the one it was due on.
A duration counts real time, so on the day the clocks go forward, ``P1D`` from midnight ends at 1 AM;
two offsets, such as ``"1D,DB"`` and ``"2D,DB"``, follow the calendar day instead.
A duration in months or years follows the calendar, so ``P1M`` from midnight ends at midnight, a month later.
An automation's forecast is believed at the time its run is dispatched, also when the period it covers starts later,
and it uses only the data recorded by then, also when its jobs wait in the queue for a while.

A single field can also be given alone, where the automation has a default for the rest.
A ``start-offset`` alone gives a forecast or schedule its default duration, and has a report end at the time of the run.
A ``duration`` alone has a forecast or schedule start at the time of the run, and is not enough for a report.
An ``end-offset`` alone is for reports only, which then start where the last successful report ended.
Before the first successful report, such a report covers the cron period before that end.
When the last successful report already reaches that end, as it does for an hourly report up to midnight after its first run of the day, the run has nothing new to report on, and queues no job.

Without offsets, a forecast starts at the time of the run, rounded down to its sensor's resolution,
a schedule starts at the time of the run, rounded down to its ``resolution`` or else to the minute,
and a report covers the period since the last successful report ended (see :ref:`automation_reports`).
The difference shows after the runner was down.
It catches up with only the latest missed run (see :ref:`running_automations`), so offsets then cover the period around that run alone,
while a report without offsets covers everything since the last successful report.

Automating schedules
--------------------

A schedule automation's parameters form a schedule trigger message, as accepted by the `[POST] /assets/(id)/schedules/trigger <../api/v3_0.html#post--api-v3_0-assets-id-schedules-trigger>`_ API endpoint (without the asset id).
Use the canonical API field names, including ``flex-model``, ``flex-context`` and ``force-new-job-creation``.
The message is passed in a file, through ``--parameters``, and validated when the automation is created.
The forecaster options above configure a forecaster, so they do not apply here, and are refused when combined with ``--type scheduling``.

A schedule automation has a data generator too, but you do not name it separately.
It is put together from choices you have already made: the flex config in the trigger message, the flex config saved on the asset tree, and the scheduler that the asset resolves to.
Because those live in two places, and the asset can be edited without touching the automation, the runner puts the generator together again on every run, and moves the automation to another data source when the combination has changed.
Editing an asset's flex-model is therefore a configuration change, and shows up as one: the schedules computed before and after it carry different data sources.
That is also why a schedule automation cannot be pinned to a data source you pick: the next run would move it off that source again.

Because the schedule is recomputed on every run, the flex config may only describe the site and its devices, not one moment.
A field with a fixed moment in it, such as ``soc-at-start`` or a ``soc-targets`` entry with a ``datetime``, is refused when the automation is created, and the error names the field.
Refer to a sensor instead, which says where to look rather than what was true once.

Without offsets (see :ref:`automation_timing`), the start is calculated afresh from the server time on each run.
It is floored to the fixed, positive ``resolution`` when given, or otherwise to the minute.
The ``duration`` must be positive; ``resolution`` does not accept durations in calendar units, such as ``P1D`` or a month, as not every one of these takes equally long (use ``PT24H`` for steps of 24 hours).
As usual, the flex-context and flex-model can also (partly) live on the asset itself, in which case a minimal trigger message suffices.

For example, this automation queues a scheduling job every hour, each time scheduling the next 12 hours:

.. code-block:: bash

    echo 'duration: "PT12H"' > trigger-message.yml
    flexmeasures add automation --asset 3 --name "Hourly schedules" --cron "0 * * * *" --type scheduling --parameters trigger-message.yml

And this one schedules the whole of the next day, every day at noon, as for a day-ahead market:

.. code-block:: bash

    flexmeasures add automation --asset 3 --name "Day-ahead schedules" --cron "0 12 * * *" --timezone Europe/Amsterdam \
        --type scheduling --start-offset 1D,DB --duration P1D

Plugin-defined automations
--------------------------

Create a plugin-defined automation with its registered type identifier and JSON or YAML files:

.. code-block:: bash

    flexmeasures add automation --asset 3 --name "Import site measurements" \
        --type site-ingestion --cron "*/15 * * * *" --timezone Europe/Amsterdam \
        --config ingestion-config.yml --parameters ingestion-parameters.yml

The registered handler determines the data generator and worker queue.
``--data-generator`` can explicitly name the registered generator; ``--source`` reuses an existing generator configuration and cannot be combined with ``--data-generator`` or ``--config``.
Forecast-specific command-line options do not apply to plugin types.
Plugin schemas validate configuration and parameters, and unknown fields are rejected.
Run a worker for the queue declared by the handler, in addition to the automation dispatcher.

The UI lists registered plugin types in their own tabs and shows their parameters, data source, input sensors, output sensors and recent jobs.
Existing actions, including editing recurrence, activation, deletion, *Copy* and *Run now*, also apply to these automations.
The *New automation* form offers each installed plugin type under *Plugin types*.
Fill in its configuration and parameters as JSON, or pick an existing data source of that type; the plugin's generator is used, so the form asks for no data generator.

API-created automations remember the user who created them.
The dispatcher and worker recheck that the user is active and can write to the output sensors.
CLI-created automations run as trusted deployment operations.
Every output sensor must still belong to the automation's asset or one of its descendants.

.. _automation_reports:

Automating reports
------------------

A report automation's parameters are report parameters, as ``flexmeasures add report`` accepts them (see :ref:`reporting`), passed in a file through ``--parameters``.
Name the reporter with ``--reporter``, and configure it with ``--config``.
As for a forecast automation, the reporter and its configuration are stored on a data source, so ``--source`` can reuse the data source of an existing reporter instead.

The sensors a report is recorded on must belong to the automation's asset or one of its descendants.
This is checked when the automation is created and immediately before each run.
A report job only records on those sensors, so a reporter that returns results for any other sensor is refused.

Its period follows :ref:`automation_timing`, with offsets or one offset and a ``duration``.
For instance, ``start-offset: "-1D,DB"`` with ``end-offset: "DB"`` reports on the whole of the previous day.
Without offsets, a report covers the period since the last successful report ended, falling back to the previous cron period on the first run.
That end is recorded by the reporting job itself, once it has succeeded, so a failed report leaves no gap: the next run starts where the last successful one ended.

For example, this automation reports on the previous day, with the offsets above in ``report-parameters.yml``.
It runs every night at 1 AM, an hour after midnight, so that the day's last readings have had time to arrive:

.. code-block:: bash

    flexmeasures add automation --asset 3 --name "Daily self-consumption report" --type reporting \
        --cron "0 1 * * *" --timezone Europe/Amsterdam \
        --reporter PandasReporter --config reporter-config.yml --parameters report-parameters.yml

.. _critical_automations:

Critical automations
--------------------

Some automations matter more to an organisation than others: a day-ahead schedule that a market
position depends on is not a weekly report. Flag such an automation as critical, and FlexMeasures
hands its failures to whatever your organisation does about them.

.. code-block:: bash

    flexmeasures add automation --asset 3 --name "Day-ahead schedules" --type scheduling \
        --cron "0 12 * * *" --critical --parameters trigger-message.yml

    flexmeasures edit automation --id 4 --critical
    flexmeasures edit automation --id 4 --not-critical

The same flag is the ``critical`` field of the automations API, and a *Critical* checkbox in the
creation and edit forms in the UI, where a critical automation's row carries a ``critical`` badge.
A copy of a critical automation is critical too.

Being critical changes nothing about how an automation runs: the same jobs are queued on the same
recurrence, and a failed dispatch is retried exactly as before (see :ref:`automation_runs`).
It changes only who is told when a run fails.

Hooking into critical failures
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

FlexMeasures takes no view on what a critical failure means for your organisation — one pages the
engineer on duty, another opens a ticket, a third writes to a status page — so it reports the
failure and leaves the business logic to you.

A hook is a callable taking one
:class:`~flexmeasures.data.services.automation_failure_hooks.CriticalAutomationFailure`, which
names the automation, its asset, the run, the stage it failed in and the error it failed on.

Register one from a plugin, next to its ``__automation_types__``:

.. code-block:: python

    def page_the_engineer_on_duty(failure):
        pager.trigger(severity="critical", summary=failure.summary)

    __automation_failure_hooks__ = [page_the_engineer_on_duty]

Or name it by dotted path in your server settings, if you would rather not write a plugin:

.. code-block:: python

    FLEXMEASURES_CRITICAL_AUTOMATION_FAILURE_HOOKS = ["my_company.ops.page_the_engineer_on_duty"]

The hooks are called when FlexMeasures has stopped trying: when a job of the run failed on a
worker, which is not retried, or when the run's last dispatch attempt has been spent (see
:ref:`automation_runs`), so that a dispatch which the next retry would have fixed does not page
anybody. A run notifies once, however many of its jobs fail, which is recorded on the run itself,
so a second dispatcher or worker does not page again.

Hooks run inside the dispatcher or worker that recorded the failure, straight after it was
recorded. Keep them quick, and put anything slow on a queue of your own: a hook that raises is
logged and skipped, and never fails the run it was told about, which has failed already.


.. _running_automations:

.. _automation_dependencies:

Waiting for other automations
-----------------------------

Some automations use what another automation produces.
For example, a report that computes flows from a stock is only correct once another report has snapped the raw meter readings of that stock to a regular grid.
Rather than staggering their cron strings and hoping the first one finishes in time, let the second automation wait for the first:

.. code-block:: bash

    flexmeasures add automation --asset 3 --name "Flows" --cron "*/5 * * * *" --timezone UTC \
        --type reporting --reporter PandasReporter --config flows-config.yml --parameters flows-parameters.yml \
        --depends-on 7

Each run of the waiting automation then waits for the latest run of automation 7 that is due at or before its own scheduled time.
It queues its jobs as soon as that run has ended successfully, and is *skipped* if it failed, so that it never computes on input that was never produced.
A skipped run says which upstream run it was skipped for, and anything waiting for a skipped run is skipped, too,
unless a runner's catch-up bound skipped it (see below).
A user who may not read that upstream automation, as it belongs to another organisation, is not told its name: to them, the run was skipped for an automation of another organisation.
A job that gets killed cannot report how it ended, so the runner looks that up in Redis on each tick: its run counts as failed, rather than leaving what waits for it waiting forever.
To have a run go ahead even when the run it waits for failed, also pass ``--allow-failure-of 7``.

An automation can wait for several others (repeat ``--depends-on``), and these can be on any asset you can read.
They may recur on another schedule, as each run waits for the latest upstream run due at or before its own scheduled time, by the upstream automation's own cron string and timezone.
For instance, an hourly forecast that waits for meter data pulled every 15 minutes runs at 10:00 once the pull due at 10:00 ended.
The other way around, a forecast every 15 minutes that waits for an hourly pull runs at 10:15, 10:30 and 10:45 on the pull due at 10:00, so a failure of that one pull has all three of them skipped.
A dependency that would have an automation end up waiting for itself is refused.

Some cases where the upstream run does not happen:

- If the upstream automation missed that time while the runner was down, its missed runs were coalesced into the run it caught up with, so the waiting run waits for that one instead.
- If the upstream automation was never going to run at that time, because it is inactive, did not exist yet, or its recurrence was reset since (by reactivating it, or by giving it another cron string or timezone), the waiting run goes ahead without it. Its run record says so.
- If the upstream automation moved past that time without any run, the waiting run is skipped (unless failure is allowed for).

Deactivating an automation cancels its scheduled runs that are still waiting, rather than having them go ahead late once it is reactivated, and what waits for them goes ahead without them.

The API takes the same as ``depends-on``, a list like ``[{"automation": 7, "allow-failure": false}]``, and on the asset's *Automations* page the creation and edit forms let you pick the automations to wait for.
By default, you pick among those listed on the page, which are those on this asset and, if you include them, on the assets below it, and you can switch to this asset only, to public assets, or to every automation you can see.
The chain in an automation's details follows the same choice, and can show all of these automations rather than only those linked to this one.
Deleting an automation others wait for warns you first, as they then run without it.

When assets are copied along with their automations, a copy waits for the copy of the automation its original waited for, if that was copied too, and for the original one otherwise.

Runs always flow downstream, from the automations that are waited for to those that wait for them.
To re-run a whole chain, for instance once the data at its start was backfilled, run its first automation along with what is downstream of it:

.. code-block:: bash

    flexmeasures jobs run-automation --automation 7 --with-downstream

Automation 7 runs right away, and each active automation that waits for it, directly or through others, gets a run that waits for the runs started along with it,
and is skipped if one of those failed, just like scheduled runs.
These runs on demand do not affect the automations' recurrence, and the runner does not retry them if their jobs failed to queue, as whoever started them is told.

To bring one automation up to date instead, run what is upstream of it first, and stop at this automation:

.. code-block:: bash

    flexmeasures jobs run-automation --automation 9 --with-upstream

The automations it waits for, directly or through others, run first, and each run waits for the runs started along with it, as above.
What waits for automation 9 does not run.

Either way, the included automations run in chain order.
With several branches, all of them run, unless you exclude one with ``--exclude``.
An automation that does not run, because you excluded it, because it is inactive, or because you may not run it, such as one on a public asset, is excluded along with what can only be reached through it.
It still runs on its own schedule, just not because of this request, and what waits for it goes by the results it already has.
The API does the same with ``POST /api/v3_0/assets/<id>/automations/<automation-id>/trigger?with-upstream=true`` (or ``with-downstream=true``) and ``exclude``,
and ``GET /api/v3_0/assets/<id>/automations/<automation-id>/run-plan?include=upstream`` (or ``include=downstream``) tells what that would come down to.
On the *Automations* page, *Run up to here* and *Run from here* show this before anything runs.

The details of an automation on the *Automations* page draw the chain it is part of, among the automations listed there:
what it waits for on the left, what waits for it on the right, and a dashed arrow where the waiting automation runs even when the one it waits for failed.
Hovering over an automation there tells its type, asset and recurrence, hovering over an arrow tells what a failure does, and clicking an automation opens its details, on the page of its own asset.
An automation that is not listed there, but that you may read, is named and can be clicked as well.

Running automations
-------------------

For automations to run on schedule, invoke the dispatcher once per minute.
The provided Docker Compose stack does this with its ``automation-runner`` service, which starts after the web server is ready.
If you host FlexMeasures without that service, set up a cron job instead:

.. code-block:: bash

    * * * * * flexmeasures jobs run-automations

Use one dispatcher for a deployment; the Docker Compose service already runs the command, so it does not need a host cron job as well.

Each due automation then queues its jobs.
If the runner misses runs, because it was down or overloaded, it catches up when it resumes: it queues only the latest missed run of each automation, rather than replaying stale ones.
Timing parameters that default to the run time are resolved when that catch-up run is queued, so it produces a current forecast, schedule or report.

When restarting a runner after a long outage, catching up on every automation may not be wanted.
To bound how old a missed run may be to still be caught up, pass ``--max-catchup`` with a number of minutes.
A missed run scheduled longer ago than that is skipped: it is recorded as a skipped run, saying why, without queueing any jobs, and the automation resumes on its next scheduled run.
The same goes for an older run which a runner left before it queued any of its jobs, such as a forecast or schedule run whose runner went down after claiming it.
A run which already queued some of its jobs is left to queue the rest, so that it does not stay half done.
The runs of a critical automation are never skipped this way: they are caught up however old they are, as your organisation counts on them.
A run waiting for a run skipped this way goes ahead on the results the skipped automation already has, as for one that was deactivated:
not catching up was a choice, so it is no reason to skip what waits for it.
The bound counts real minutes, so a 02:30 run is 75 minutes old at 02:45 on the night the clock goes back.

.. code-block:: bash

    flexmeasures jobs run-automations --max-catchup 60  # only catch up on runs missed in the last hour

The bound suits restarting a runner, more than running it from cron.
A tick that comes late, after a crashed tick, a slow cron or a database restart, would skip the run it was due to queue,
so an hourly automation would wait an hour for its next run.
If you keep the bound in the cron line, give it a few minutes, rather than 0.

Each scheduled run a runner picks up is recorded durably, so a queueing attempt which fails can be retried without duplicating the jobs it already created.
See :ref:`automation_runs`.

The jobs record how they were created, which is shown on the asset's status page (UI), where recent jobs are listed.

.. _automation_runs:

Runs and retries
----------------

Every scheduled run a runner picks up gets a record in the database, which outlives the jobs it creates (jobs in Redis expire).
These records expire, too, though much later: once an hour, the runner deletes the runs that are older than their automation type's time-to-live (by default 14 days for types whose jobs go to the ingestion queue, such as those of plugins that import data, 90 days for the scheduling queue and 60 days for other types).
It always keeps the latest run of each automation, and a failure that monitoring has not reported yet.
See :ref:`automation_dblogs_ttl`.
The runner claims the run before doing any work, and the database allows only one record per automation, scheduled time and revision, so two runners started in the same minute cannot both execute it.
A claim comes with a lease: while one runner holds a live lease on a run, no other runner touches it, and once that lease expires the run is up for grabs again, which is how a runner that died mid-queueing hands its work over.

Before queueing anything, the runner writes down the plan for the run: the parameters it will use and the individual jobs it intends to create, each with its own logical name and a job ID derived from the run.
This is what makes a retry safe.
A run which failed before queueing anything is dispatched again in full.
A run which queued only some of its jobs resumes from the same plan, recognizes the jobs already in Redis by their IDs, and queues only the ones still missing, so a retry never duplicates work, and never silently drops it either.
Because the plan is stored, a retry hours later still uses the parameters the run was planned with, even if the automation has been edited since.
A forecast start the automation left to the run time is resolved on the first attempt and stored with those parameters, so a run resumed hours later still forecasts the window its first attempt started on.
The same goes for the time up to which a forecast uses recorded data, so a resumed run forecasts with the data its first attempt had, not with data recorded since.

A dispatch which fails is attempted again, each time after a longer wait, and stops being attempted after five attempts.
A dispatch that keeps failing usually fails for a reason no retry fixes, such as a sensor that was deleted,
and the run's record says what went wrong on each attempt.
An automation can set both itself (see :ref:`automation_retry_settings`).

The runs of the built-in automation types are retried this way, and those of a plugin's type if its plugin declares that safe with ``safe_to_requeue=True`` (see :ref:`plugin_automation_types`).
A plugin that queues its jobs in a way of its own, rather than leaving that to FlexMeasures, should only declare that if a second attempt cannot queue the same work twice.
The runs of a type whose plugin is no longer installed are not retried.
FlexMeasures names each job after the run it belongs to, rather than letting them take a fresh identity on every dispatch,
which is what lets a second attempt tell the jobs the first one queued from the ones it still owes:
a schedule run that queued two of its three devices queues the third, and schedules no device twice.
A schedule start the automation left to the run time is resolved on the first attempt and stored with the run's parameters,
so the devices a resumed run still owes are scheduled for the same window as the devices it already queued.
A report run and the run of a plugin's type have one job each, so a second attempt queues it only if the first one did not,
and a report covers the window that was resolved when its job was first planned.

A run also records each job it created, and how that job ended, which is what its *execution* state describes.
This holds for every type of automation: a schedule run records its scheduling job (or, for a sequential schedule, each device job and the job wrapping them up),
a report run its reporting job, and a plugin run the job its plugin queued.
A run which queued no jobs, such as a report run with nothing new to report on, has succeeded.
A job which a schedule queues to fall back on a simpler scheduler is not one of the run's jobs, so a run whose schedule fell back has failed, with the error that made it fall back.

A run tracks two things separately: how far its *dispatch* got (``pending``, ``claimed``, ``waiting``, ``partially_queued``, ``queued`` or ``failed``), and how its *execution* by the workers ended (``pending``, ``running``, ``succeeded``, ``failed``, ``canceled`` or ``skipped``).
A run is ``waiting`` while the runs it depends on have not ended yet, and ``skipped`` if one of them failed (see :ref:`automation_dependencies`).
Each attempt to dispatch a run is recorded too, with the runner which made it, what it queued, and why it failed if it did.
This is what an operator needs to tell a run which failed before queueing anything, one which queued half its work, and one which queued everything but then failed while computing, apart from each other.

Editing an automation's cron string, timezone, parameters or data generator config, or reactivating it, counts up its revision.
Runs from before and after the change therefore stay distinct, even when they fall on the same scheduled UTC time.

.. _automation_retry_settings:

Retrying failed jobs
^^^^^^^^^^^^^^^^^^^^

A job can fail for a passing reason after it was queued, such as an API call that timed out, or a worker that restarted during a deploy.
An automation can retry such jobs, so that the work is not missing until its next run.

If the platform failed the job, it is always retried, also with ``max-job-retries`` set to 0:

- once if the worker running it disappeared (``AbandonedJobError``), such as when its server restarted,
- up to twice if it lost its connection to the database or Redis, or was the victim of a deadlock in the database.

For any other failure, such as missing data, a time-out, an infeasible schedule or a job that was killed for using too much memory, ``max-job-retries`` says how often to retry it.
All retries of a job share one count, and a higher ``max-job-retries`` also applies to the failures above.
A job that is queued again only because it waited for a job that failed, such as a later device of a sequential schedule, keeps all of its own retries.

For example, an automation that computes a schedule every hour, with ``max-job-retries`` set to 2 and ``job-retry-delay`` set to ``PT10M``,
queues a failed scheduling job again at least 10 minutes after it failed, and once more at least 10 minutes after that, should it fail again.

- Only the jobs that failed are queued again, under the job ID they had, and with the arguments they had.
  So are the jobs that failed because they waited for one of them, such as the later devices and the wrap-up job of a sequential schedule,
  but these are queued only once the job they wait for has succeeded.
  Jobs that succeeded are not run again.
- Retries stop once the automation's next run is due, as that run computes the same results anew,
  and an older schedule must not overwrite a newer one.
  They also stop when the automation is deactivated, or when a job fails more often than it may be retried.
- While a failed job is still to be retried, its run counts as running, rather than failed.
  So the run is neither reported by ``flexmeasures monitor automations`` nor handed to the critical-failure hooks,
  and the runs that wait for it keep waiting, until its retries succeed, or run out.
  Only a runner queues a retry, though, so a run whose retry has been due for longer than the monitor's ``--stuck-after-minutes`` is reported as stuck, as no runner came to queue it.
  A run whose retries made up for every failure has succeeded, and each of its jobs records how often it was retried.
- Forecast, schedule and report automations can retry their failed jobs.
  An automation of a plugin's type can, too, if the plugin declares that running its jobs again does no harm (see :ref:`plugin_automation_types`).
- Runs on demand are not retried.

The runner (``flexmeasures jobs run-automations``) queues the retries on its tick, and a job that succeeds queues the jobs that waited for it right away.
Several runners may tick at once: each retry is claimed in the database first, so only one of them queues it.
So a retry is queued on the first tick once its delay has passed: with the runner ticking every minute, a ``PT10M`` retry comes 10 to 11 minutes after the failure, never sooner.

Each automation has four settings for this, in the API, in ``flexmeasures add automation`` and ``flexmeasures edit automation``, and on the Automations page, under *Retries*:

.. list-table::
   :header-rows: 1

   * - Setting
     - Default
     - Meaning
   * - ``max-job-retries``
     - 0
     - How often a failed job is queued again (up to 10). The default only retries jobs that the platform failed, see above.
   * - ``job-retry-delay``
     - ``PT1M``
     - How long a failed job waits before it is queued again, as an ISO 8601 duration of at most a day.
   * - ``max-dispatch-attempts``
     - 5
     - How often a runner tries to queue the jobs of a run, the first try included (up to 20).
   * - ``dispatch-retry-delay``
     - growing
     - How long to wait between two tries to queue a run's jobs. By default, the wait grows after each try: none after the first, then 1, 2, 4 minutes, and so on, up to an hour.

An automation of a plugin's type can only set these if the plugin declares that safe, separately for each pair (see :ref:`plugin_automation_types`):
``max-job-retries`` and ``job-retry-delay`` with ``safe_to_retry=True``, and ``max-dispatch-attempts`` and ``dispatch-retry-delay`` with ``safe_to_requeue=True``.

A delay that is set is waited before every retry, so that ``PT10M`` retries at least 10 minutes apart.
In ``flexmeasures edit automation``, pass ``default`` to put a setting back to its default.

.. _monitoring_automations:

Monitoring automation runs
--------------------------

As a host, you can have FlexMeasures email you a digest of the automation runs that failed, by running ``flexmeasures monitor automations`` regularly, for instance every hour:

.. code-block:: bash

    0 * * * * flexmeasures monitor automations

A run is reported when its execution failed, when it has been executing for longer than six hours, when its jobs were queued more than 30 minutes ago and no worker started any of them,
or when its dispatch failed and will not be attempted again.
A scheduled run therefore counts once its dispatch attempts are used up (five, unless its automation sets another number, and one for a plugin's type that does not declare its runs safe to queue again), and a run on demand after its first failed attempt.
The six hours are set by :ref:`monitor_automations_stuck_after`, and ``--stuck-after-minutes`` overrides that setting.
The 30 minutes are set by :ref:`monitor_automations_not_started_after`, and ``--not-started-after-minutes`` overrides that setting.
For such a run, the digest names the queues its jobs wait in, such as ``forecasting``, so that you know which workers to look at:
most likely none is running, or none listens to that queue.

The digest also lists, under "Runs not dispatched", each active automation with a run that has been due for more than 15 minutes, which no runner dispatched.
That most likely means that ``flexmeasures jobs run-automations`` is not running, while it should run every minute, for instance from cron.
The 15 minutes are set by :ref:`monitor_automations_not_dispatched_after`, and ``--not-dispatched-after-minutes`` overrides that setting.
An automation is reported once per outage, rather than once per missed run: it is reported again only after a runner dispatched one of its runs (or skipped it, see ``--max-catchup``), and then missed another.
Once the runner is back, it catches up as usual (see :ref:`automation_cursor`).
These checks run where the monitor runs, so a host that is down altogether goes unnoticed by them.

Each run is reported once, so if one monitoring run is missed, the next one still reports what failed in the meantime.
Repeated failures of an automation are collapsed into one entry, saying how often it failed, when it first and last did, and with which error.
No email is sent when nothing failed and every run was dispatched.

Every automation is monitored, unless it opts out, for instance an experiment whose failures nobody needs to hear about.
Untick *Monitored* on the Automations page, create it with ``flexmeasures add automation --unmonitored``, switch it with ``flexmeasures edit automation --monitored/--unmonitored``, or send ``"monitored": false`` to the API.
Its runs are then left out of every digest.
They are not marked as reported, though, so once the automation is monitored again, the next digest reports the runs that failed in the meantime,
saying how many of them failed while it was not monitored, and when monitoring was switched back on.
Only the host's admins, the account-admins of the asset's organisation and its consultants may switch monitoring off or on, as it decides what the recipients of the digest hear about.
Switching it off only keeps the automation out of these digests; the automation runs as before.

The digest goes to :ref:`default_monitoring_mail_recipients`, or to whoever you name with ``--recipient`` (a user ID or an email address, as often as needed).
The command stays out of ``flexmeasures jobs run-automations``, so that a problem with monitoring, such as an unreachable mail server, never holds up the automations themselves.

Users choose the organisations whose automations they hear about, in the *Notifications* dialogue on their own user page (``/logged-in-user``), or, for account admins, on the page of a user in their account (``/users/<id>``).
Each user then receives at most one email per monitoring run, listing only the automations of the organisations they are subscribed to that they can see:
a user hears about the organisations they ticked, not about every failure they may read, which is stricter than the former ``--notify-users`` flag that went by the ACL alone.
The dialogue offers a checkbox per organisation: the user's own organisation, and — for users with the ``consultant`` role — each client organisation.
Without a tick or an untick, the role decides: account admins are subscribed to their own organisation, and consultants to each client organisation of theirs, so new admins, consultants and client organisations are covered from day one.
Inactive users and users without an email address are skipped.
Only a tick or untick that differs from the role is stored, so a box left as the role sets it keeps following the role: an account admin who loses that role stops hearing about their own organisation, and a user who gets it starts hearing about it, even if they saved the dialogue before.
A subscription counts only while the user may still monitor that organisation: a consultant who loses the ``consultant`` role is not mailed about client organisations until the role is back, and a user who moves to another organisation is not mailed about the one they left; a tick they made there is kept, shown ticked and disabled in the dialogue, with a warning that it has no effect for now.
Automations on public assets belong to no organisation, so they only appear in your digest, which keeps listing every failed run.

Users only hear about failures they can do something about, and read in plain words what is wrong and what they can do:

- a sensor misses more data than the forecaster's ``missing-threshold`` allows (by default, any gap is filled in, so the forecast does not fail), or there is too little historical data,
- there are no prices for the period to schedule,
- no schedule can meet the limits that are set for the devices and the site,
- the user whom the automation runs as is inactive, or has no access to the asset or a sensor.

All other failures are left to you as the host, and only appear in your digest:
those of the platform (such as a lost database connection or a worker that disappeared), data missing on a public sensor (such as day-ahead prices, which only you can add), runs that are stuck, whose jobs no worker started or that were not dispatched, and errors FlexMeasures has no explanation for.
A user with no failures they can do something about gets no email.

A run counts as reported once your digest is sent, so a user digest that cannot be delivered is logged, and not sent again.
To keep the per-user digests out of one run, add ``--no-notify-users``: nobody's subscription changes, and the runs still count as reported, as your own digest was sent.

Running one automation on demand
--------------------------------

Besides its recurring runs, a single automation can be run now, once.
This is useful to try out a new automation, to re-run one after fixing what made it fail, or to refresh its results after late input data arrived.

.. code-block:: bash

    flexmeasures jobs run-automation --automation 4

The same is available in the API, as `[POST] /assets/(id)/automations/(automation-id)/trigger <../api/v3_0.html#post--api-v3_0-assets-id-automations-automation-id-trigger>`_, and in the UI, as *Run now* in the automation's *Actions* menu on the asset's *Automations* page.
That menu also lets you edit, copy, deactivate (or activate) and delete the automation.

.. image:: https://github.com/FlexMeasures/screenshots/raw/main/screenshot_automation_actions.png
    :align: center
..    :scale: 40%

|

The automation runs with the parameters it was created with, and the jobs it queues are recorded as its jobs, just like the jobs of a recurring run.
An on-demand run does not affect the automation's recurrence: its cursor (see :ref:`automation_cursor`) stays where it was, so the next recurring run still happens as scheduled, and a run missed while the runner was down is still caught up.
Inactive automations can be run this way, too, which is how you can try one out before activating it.
An on-demand run does not wait for the automations this one depends on, as it is meant to run now.

Unlike a recurring run, an on-demand run is not protected against being started twice: asking for two runs in a row queues two runs.

Viewing automations
-------------------

Automations defined on an asset can be viewed on the asset's *Automations* page in the UI, and listed with the API endpoint `[GET] /assets/(id)/automations <../api/v3_0.html#get--api-v3_0-assets-id-automations>`_.
Automations are usually defined on a sub-asset, so the page lists what runs anywhere below the asset as well, naming the asset each automation belongs to.
Turn *Include automations of sub-assets* off to see only the automations defined on the asset itself; the choice is remembered for your next visit.
The API endpoint does the same, and takes ``include-child-assets=false`` to narrow the listing.
Either way, only the assets you may read are included.

.. image:: https://github.com/FlexMeasures/screenshots/raw/main/screenshot_asset_automations.png
    :align: center
..    :scale: 40%

|

The page shows how far off each automation's next scheduled run is, such as "in 6 minutes" or "tomorrow" (excluding any pending catch-up run).
Hovering it gives the exact time, read on the automation's own timezone, together with the recurrence it follows.
Created At reads on that same clock.
The page brings itself up to date once a minute, so runs and job counts appear without reloading; it holds off while the tab is in the background, or while a panel or menu is open.

An automation's *Info* panel shows the sensors it reads from and writes to, linking to each sensor's page, and the data source it records under, together with the configuration that data source was created with.
It also summarizes the automation's recent runs and their outcomes (see :ref:`automation_runs`).
Conversely, a sensor's page lists the automations that write data to it.

.. image:: https://github.com/FlexMeasures/screenshots/raw/main/screenshot_automation_info.png
    :align: center
..    :scale: 40%

|

.. _automation_status:

Whether an automation can run
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

An automation can look like any other while every run of it is refused,
for instance because the user it runs as was deactivated, or a sensor it reads from was deleted,
or while its runs start, but their jobs fail, for instance because the asset it schedules no longer has a price.
Its status says so: the page marks such an automation *runs refused* or *runs failing* (hover the badge to read why),
the API gives a ``status`` with each automation, and ``flexmeasures show automations`` has a *Status* column.

The status is ``ok`` when runs can start, and ``runs-refused`` when they cannot, with one of these reasons:

- ``run-user-inactive``: the user the automation runs as was deactivated or deleted.
- ``run-user-lacks-access``: that user may not read one of its sensors, or may not record data on one it writes to.
- ``plugin-unavailable``: the plugin that defines its type, or its data generator, is not installed or not enabled on this server.
- ``definition-invalid``: its parameters or configuration no longer hold, say because a sensor they name was deleted.

For example, ``{"state": "runs-refused", "reason": "run-user-inactive", "message": "Automation 6 runs as former-colleague (user 12), who is missing or inactive.", "since": "2026-12-01T09:00:00+00:00"}``.

Runs that can start are ``runs-failing`` when the jobs of the latest run that ended failed, with the reason ``jobs-failed`` and the error they failed on,
for example ``"Its latest run failed on ValueError: Missing consumption price for commodity 'electricity'."``.
The next run that works sets the status back to ``ok``, and so does an edit of the automation's definition or recurrence, until one of its runs fails again.
More reasons may be added later.

The status is stored on the automation rather than worked out each time, so that listing many automations stays fast.
It is updated after each run, and when the automation is created or edited, when the user it runs as is changed or deleted, and when a sensor it involves is deleted.
Other changes, such as a plugin being uninstalled or an organisation losing access to a sensor, show after the automation's next run.
An automation that existed before statuses were introduced reads ``unknown`` until then.
The runs themselves record how each of their jobs went (see :ref:`automation_runs`).
To fix refused runs, edit the automation, for instance to take over its runs (see :ref:`automation_edit`).

Each row's *Actions* menu also offers *Copy*, which opens the creation form with that automation's type, recurrence, timezone and parameters filled in, and its data source already selected.
It is a starting point for a variation on an existing automation, such as the same forecast on a different recurrence, rather than a command of its own: nothing is created until you submit the form, and you can change anything in it first.
The copy is created inactive, so that it does not start running while you are still working on it, and it is named after the original with a ``(copy)`` suffix.

.. _automation_cursor:

Appendix: how the runner decides what is due
--------------------------------------------

This section describes the bookkeeping behind the catch-up behaviour above.
You do not need it to use automations.

The runner is a stateless command, executed once a minute by Docker Compose or cron, so it needs a durable record of how far each automation has gotten.
That record is one timestamp per automation, its *cursor*: the scheduled time of the most recent run the automation has committed to.
Runs at or before the cursor are never queued again.
Before queueing any jobs, the runner advances the cursor to the run it is about to queue, and saves it.
The cursor therefore records that a run was claimed, not that queueing or the task itself succeeded.

Keeping a single moving timestamp is what makes the catch-up behaviour above fall out: a runner that has been down catches up by moving the cursor straight to the latest due run, rather than replaying every run it missed.
The cursor also decides who may claim a newly due run, because it is advanced with a conditional update which only one of two runners started in the same minute can win.
What happened to a run once it is claimed is kept in its own record instead (see :ref:`automation_runs`), which is why the cursor alone says nothing about whether queueing or the task succeeded.

A new automation starts from its creation minute and does not replay runs from before it existed.
Changing its cron expression or timezone, or reactivating it, restarts from the time of that change.
Deactivated automations do not accumulate catch-up work.
After upgrading an existing installation, runs scheduled before the upgrade are not replayed.

Daylight-saving-time transitions follow wall-clock semantics.
If the clock skips a scheduled local time in spring, that run happens once at the transition boundary.
If a scheduled local time occurs twice in autumn, the first instance is the canonical run and the repeated instance is not queued again.
