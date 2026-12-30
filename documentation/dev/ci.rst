.. _continuous_integration:

Continuous integration
======================

We run three GitHub Action workflows on each pull request.
They are designed to only let code through that meets our quality guidelines and (more importantly) is expected not to break things.

You can find their configuration in `.github/workflows`.

Build
-------

This workflow builds the FlexMeasures Docker image and runs the basic toy tutorial in it.

It adds an account and user, creates a battery asset, uploads some price data and then computes a schedule.

Lint and test
--------------

This workflow first lints the code (using Flake8, Black and MyPy).
The configuration for these dev-tools should mirror what developers use (see `.pre-commit-config.yml`), so that there are few surprises when you push code (see also :ref:`developing`).

Then, we actually run the whole test suite (which you would run locally with `uv run poe test`).

Only code that passes both of these workflow steps is allowed to be merged.

.. _ci_upgrade:

Upgrade
-------

This workflow checks that ``flexmeasures db upgrade`` works on a database that is in use, as a migration can work on an empty database and still fail on, or damage, existing data.

It installs a released version from PyPI, and uses it to fill a database: with prices, a schedule, reports, an automation that ran, users, annotations and audit logs.
Then it installs the code under test, upgrades that database, and checks that all of this reads back unchanged and that FlexMeasures goes on computing with it.

The releases to upgrade from are listed in ``tests/e2e/test_upgrade.py``, and updating them is a step of the :ref:`release process <release_process>`.
The test needs a PostgreSQL and a Redis server of its own, so ``uv run poe test`` leaves it out; ``tests/e2e/stack.py`` lists the settings to run it with.

