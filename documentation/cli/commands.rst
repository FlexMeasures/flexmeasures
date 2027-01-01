.. _cli:

CLI Commands
=============================

FlexMeasures comes with a command-line utility, which helps to manage data.
Below, we list all available commands.

Each command has more extensive documentation if you call it with ``--help``.

We keep track of changes to these commands in :ref:`cli-changelog`.
You can also get the current overview over the commands you have available by:

.. code-block:: console

    flexmeasures --help
    flexmeasures [command] --help


This also shows admin commands made available through Flask and installed extensions (such as `Flask-Security <https://flask-security-too.readthedocs.io>`_ and `Flask-Migrate <https://flask-migrate.readthedocs.io>`_),
of which some are referred to in this documentation.


``add`` - Add data
------------------

================================================= =======================================
``flexmeasures add initial-structure``            Initialize structural data like users, roles and asset types. 
``flexmeasures add account-role``                 Create a FlexMeasures tenant account role.
``flexmeasures add account``                      Create a FlexMeasures tenant account.
``flexmeasures add plan``                         Create a plan, which sets rate limits and quotas for the accounts on it.
``flexmeasures add user``                         Create a FlexMeasures user.
``flexmeasures add asset-type``                   Create a new asset type.
``flexmeasures add asset``                        Create a new asset.
``flexmeasures add sensor``                       Add a new sensor.
``flexmeasures add beliefs``                      Load beliefs from file.
``flexmeasures add source``                       Add a new data source.
``flexmeasures add forecasts``                    Create forecasts.
``flexmeasures add schedule``                     Create a schedule for a an asset.
``flexmeasures add holidays``                     Add holiday annotations to accounts and/or assets.
``flexmeasures add annotation``                   Add annotation to accounts, assets and/or sensors.
``flexmeasures add toy-account``                  Create a toy account, for tutorials and trying things.
``flexmeasures add report``                       Create a report.
``flexmeasures add automation``                   Add an automation: a recurring task (computing forecasts, schedules or reports) on an asset, with its own cron timezone.
``flexmeasures add connector``                    Register a connector for an asset, which pairs with this server by the installation code printed, and then checks in.
``flexmeasures add connector-installation-code``  Hand out a new installation code for a registered connector.
================================================= =======================================


``show`` - Show data
--------------------

================================================= =======================================
``flexmeasures show accounts``                    List accounts.
``flexmeasures show account``                     Show an account, its users and assets.
``flexmeasures show users``                       List users with their email address, optionally by role, and save them to a file.
``flexmeasures show asset-types``                 List available asset types.
``flexmeasures show asset``                       Show an asset and its sensors.
``flexmeasures show assets``                      Show all assets for a given account or public assets.
``flexmeasures show automations``                 List automations, or show one automation in detail.
``flexmeasures show plans``                       List plans, with the rate limits they set.
``flexmeasures show roles``                       List available account- and user roles.
``flexmeasures show data-sources``                List available data sources.
``flexmeasures show beliefs``                     Plot time series data.
``flexmeasures show reporters``                   List available reporters.
``flexmeasures show report-templates``            List prepared report templates, or print one in full.
``flexmeasures show schedulers``                  List available schedulers.
``flexmeasures show chart``                       Export charts to PNG or SVG.
``flexmeasures show forecasters``                 List available forecasters.
================================================= =======================================



``edit`` - Edit data
--------------------

================================================= =======================================
``flexmeasures edit attribute``                   Edit (or add) an asset attribute or sensor attribute.
``flexmeasures edit plan``                        Edit a plan's name, rate limits and quotas, or retire it.
``flexmeasures edit reset-rate-limit``            Reset an account's rate limits, so that its requests are accepted again straight away.
``flexmeasures edit secret``                      Edit (or add) an encrypted secret on an account or asset.
``flexmeasures edit resample-data``               Assign a new event resolution to an existing sensor and resample its data accordingly.
``flexmeasures edit transfer-parenthood``         (Re)assign parent assets.
``flexmeasures edit transfer-ownership``          Transfer the ownership of an asset and its children to a different account, along with the connectors which were added to them.
``flexmeasures edit automation``                  Edit an automation's name, recurrence, timezone, activation status, parameters, data generator or the user it runs as.
================================================= =======================================

``delete`` - Delete data
------------------------

================================================= =======================================
``flexmeasures delete structure``                 Delete all structural (non time-series) data, like assets (types), roles and users.
``flexmeasures delete account-role``              Delete a tenant account role.
``flexmeasures delete account``                   Delete a tenant account & also their users (with assets and power measurements).
``flexmeasures delete user``                      Delete a user & also their assets and power measurements.
``flexmeasures delete asset``                     Delete an asset & also its sensors and data.
``flexmeasures delete secret``                    Delete an encrypted secret from an account or asset.
``flexmeasures delete sensor``                    Delete a sensor and all beliefs about it.
``flexmeasures delete beliefs``                   Delete time series data (beliefs).
``flexmeasures delete measurements``              Delete measurements (with horizon <= 0).
``flexmeasures delete prognoses``                 Delete forecasts and schedules (forecasts > 0).
``flexmeasures delete unchanged-beliefs``         Delete unchanged beliefs.
``flexmeasures delete nan-beliefs``               Delete NaN beliefs.
``flexmeasures delete automation``                Delete an automation.
``flexmeasures delete connector``                 Revoke a registered connector: invalidate its tokens and deactivate its user.
================================================= =======================================


``monitor`` - Monitoring
------------------------

================================================= =======================================
``flexmeasures monitor latest-run``               Check if the given task's last successful execution happened less than the allowed time ago.
``flexmeasures monitor last-seen``                Check if given users last contact (via a request) happened less than the allowed time ago.
``flexmeasures monitor automations``              Email a digest of the automation runs that failed, or were not dispatched, since the last check.
================================================= =======================================


``jobs`` - Job queueing
-----------------------

================================================= =======================================
``flexmeasures jobs run-worker``                  Start a worker process for forecasting and/or scheduling jobs.
``flexmeasures jobs show queues``                 List job queues and number of current jobs.
``flexmeasures jobs clear-queue``                 Clear a job queue.
``flexmeasures jobs delete-queue``                Delete a job queue.
``flexmeasures jobs save-last``                   Save the last n jobs of your choice to a file. 
``flexmeasures jobs run-job``                     Run a single job (useful for debugging it)
``flexmeasures jobs inspect-job``                 Inspect a background job and print its current status, result and metadata.
``flexmeasures jobs stats``                       Show estimated live statistics of the queueing system.
``flexmeasures jobs check-source-references``     List waiting jobs that refer to a data source which no longer exists, or which a database upgrade will merge.
``flexmeasures jobs run-automations``             Handle due and missed forecast automation runs (invoke once per minute, e.g. via cron).
================================================= =======================================


``db-ops`` - Operations on the whole database
---------------------------------------------

================================================= =======================================
``flexmeasures db-ops disable-timescaledb``       Store time series data in a plain table again, after ``enable-timescaledb``.
``flexmeasures db-ops dump``                      Create a dump of all current data (using ``pg_dump``).
``flexmeasures db-ops enable-timescaledb``        Store time series data in a compressed TimescaleDB hypertable (optional, needs TimescaleDB on the server).
``flexmeasures db-ops load``                      Load backed-up contents (see ``db-ops save``), run ``reset`` first.
``flexmeasures db-ops reset``                     Reset database data and re-create tables from data model.
``flexmeasures db-ops restore``                   Restore the dump file, see ``db-ops dump`` (run ``reset`` first).
``flexmeasures db-ops save``                      Backup db content to files.
================================================= =======================================
