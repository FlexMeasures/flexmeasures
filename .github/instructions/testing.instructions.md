---
applyTo: "flexmeasures/**/tests/**/*.py"
---
# Testing Conventions

## Run the full test suite

Before finishing a session and requesting a review, run the complete test suite:
partial test runs are insufficient, because FlexMeasures has interconnected systems where changes in one area affect others.

```bash
uv sync --group test
uv run poe test
```

Intermediate full test runs are encouraged when appropriate (e.g., after a significant refactor).
During active development, targeted runs (`pytest path/to/test_module.py`) are acceptable for quick iteration,
but must not substitute for the full suite at session close.

CI runs the tests in parallel, with `-n 4 --dist loadfile` (pytest-xdist).
Each worker uses a database of its own, named after the test database and the worker (e.g. `flexmeasures_test_gw0`), see `use_worker_database` in `flexmeasures/conftest.py`.
To do the same locally, create those databases first (see `documentation/dev/setup-and-guidelines.rst`).

## Run the doctests too

CI runs `pytest --doctest-modules`, with a list of `--ignore`s and a `-k` filter (see the test step in `.github/workflows/lint-and-test.yml`).
Neither `poe test` nor the `addopts` in `pyproject.toml` include doctests,
so a green local run can still fail in CI on a docstring example alone, for instance after a dependency upgrade.
Before pushing a dependency change or a docstring example, run the doctests with the same `--ignore` and `-k` arguments as the workflow.

A doctest that shows a pint `Quantity` should `print()` it rather than rely on its `repr`,
because the `repr` differs between pint versions.

## Never migrate the test database

Do not run `flexmeasures db upgrade` (or `flask db upgrade`) against the test database to check a migration.
Pytest owns that database: the `db` fixture runs `drop_all()` and `create_all()` and expects nothing else in it.
The migration chain creates legacy tables (`power`, `price`, `weather`, `market`, `asset`, …) that are not in the current models,
so `drop_all()` leaves them behind, and since `market` holds a foreign key onto `sensor`,
every later `drop_all()` fails with `DependentObjectsStillExist` and the whole suite errors at setup.
`flexmeasures db downgrade base` does not undo it either: an early revision's downgrade recreates a table that still exists, and the chain stops halfway.

Verify a migration on a scratch database instead.
If the test database was migrated by accident, drop the legacy tables explicitly:

```sql
DROP TABLE IF EXISTS power, price, weather, market, market_type, weather_sensor, weather_sensor_type,
    asset, asset_type, role, roles_users, alembic_version CASCADE;
```

Pytest's own `drop_all()` then clears the model tables, and the database is empty again.

## Failures that only show up in a subset run

Some tests assert on warnings or on the deduplication of log records,
which is process-global state that depends on what ran before them in the same process.
Such tests can fail when only part of the suite runs (e.g. `pytest flexmeasures/utils flexmeasures/data`), yet pass in a full run.
Before attributing a failure in a subset run to your change, run the same subset on the merge base and compare,
or run the full suite.

## Run the full module after changing any test

When you fix or add a single test, always run the entire test module before closing:

```bash
pytest flexmeasures/path/to/test_module.py -v
```

Fixing one test can break adjacent tests in the same module when they share mutable module-scoped fixtures.

## Database fixture selection

| Fixture | When to use |
|---------|-------------|
| `db` | Read-only tests — queries only, no mutations |
| `fresh_db` | Tests that create, update, or delete data |

Using `db` when data is mutated causes `DetachedInstanceError` and flaky cross-test contamination.

### Never mix `fresh_db` and `db` in the same module

`fresh_db` is function-scoped and calls `_db.drop_all()` before and after each test.
If a `db` test (module-scoped) is open at the same time,
`drop_all()` will block forever waiting for the module-scoped connection to release its locks — **hanging CI indefinitely**.

**Rule:** every test module must use either `db` OR `fresh_db` — never both.

Put `fresh_db` tests in a dedicated `*_fresh_db.py` sibling module, following the established convention:

```
# ✅ Correct structure
test_api_v1_1.py            ← uses `db`
test_api_v1_1_fresh_db.py   ← uses `fresh_db`

test_utils.py               ← uses `db`
test_utils_fresh_db.py      ← uses `fresh_db`

# ❌ Wrong: mixes both fixtures in one file
test_utils.py               ← uses `db` AND `fresh_db`  ← CI will hang
```

## Running two suites at once

Two pytest processes need a database *and* a Redis database of their own.
Pointing them at separate Postgres databases is not enough: `FLEXMEASURES_REDIS_DB_NR` defaults to `0` for every run,
and the `clean_redis` fixtures call `flushdb()`, so each run erases the other's keys and both hang.
Set both:

```python
# a pytest plugin on PYTHONPATH, run with `pytest -p <plugin>`
from flexmeasures.utils import config_defaults

config_defaults.TestingConfig.SQLALCHEMY_DATABASE_URI = "postgresql://...:5432/fm_test_<name>"
config_defaults.TestingConfig.FLEXMEASURES_REDIS_DB_NR = <n>  # one per concurrent run
```

Redis offers databases 0-15 per default, so there are plenty to hand out.

### After killing a stalled run

A pytest process that is killed leaves its Postgres backends behind, `idle in transaction`,
holding the locks that the next run's `drop_all()` waits for.
Before terminating anything, look at what is actually blocking:

```sql
SELECT pid, state, pg_blocking_pids(pid), backend_start, now() - state_change AS idle_for
FROM pg_stat_activity WHERE datname LIKE 'fm_test%';
```

A blocked pair usually belongs to the *running* suite rather than a dead one,
and terminating a live backend kills the connection a fixture is using, so a test errors with `server closed the connection unexpectedly`.
Terminate only where the owning pytest is gone and the session has been idle for minutes.

## API test isolation

```python
# ✅ Correct: use the requesting_user fixture
def test_my_endpoint(client, requesting_user):
    response = client.get("/api/v3_0/...")

# ❌ Wrong: manually patching _check_token breaks the auth flow
with patch("flexmeasures.api.common._check_token"):
    ...
```

## Test design intent

Before changing a test that fails, investigate whether the test is intentionally designed to catch a production bug:

1. Read what the test is doing and why.
2. Check the production code for the real bug.
3. Only modify a test if you can prove the test design is wrong.

A failing test often reveals a production bug, not a test bug.

## Prove a new test can fail

A test that never fails asserts nothing, and reads exactly like one that works.
Before calling a new test done, break what it covers — comment out the constraint, invert the condition — and confirm it goes red, then restore.

Watch for assertions that depend on the problem having a unique answer.
An optimisation test over devices with no incentive to move has the same optimum with or without the constraint, so it passes either way.
In `test_highspy_equivalence.py`, where two backends are compared, also disable the new code path on one side:
a scenario that survives that is comparing two no-ops.
Both traps have been hit — a balance-group scenario there passed with the constraint it was named after entirely disabled.

Say in the PR description what you broke to prove it — a reviewer cannot tell a binding test from a vacuous one by reading it.

## Tests of a data migration

A migration that moves, merges or rewrites data deserves tests that run its functions against a real database,
importing the migration from `flexmeasures.data.migrations.versions`.

Keep such tests as long as the migration is unreleased: it is still being changed, and they are what catches a change that breaks it.
Remove them in the release cycle after the release that ships the migration.
From then on the migration no longer changes, while the models these tests build their data with keep moving,
so they would only break for reasons nobody should fix in a migration that has shipped.

## Module-scoped fixture state

Module-scoped fixtures are shared across tests.
When modifying shared objects (e.g. `asset.sensors_to_show`), reset them to the column default — not to `None` — in teardown:

```python
# ✅ Reset to column default (empty list)
asset.sensors_to_show = []

# ❌ Reset to None (may cause unexpected ValidationError downstream)
asset.sensors_to_show = None
```

## Scheduling tests: give each its own parent asset

`Sensor.__init__` moves legacy sensor attributes (such as `capacity_in_mw`) into the flex-model of the sensor's asset,
and the module-scoped `flexible_devices` and `inflexible_devices` fixtures do this to the shared `building` asset.
A scheduler triggered on `building` then merges `asset.get_flex_model()` (that asset and all its descendants) into the flex-model it was given,
so a later test in the same module schedules an extra device it never asked for.
Such tests pass on their own and fail in module order.

A test that schedules a multi-device flex-model should create a fresh parent asset of its own
(see `_add_parent_site` in `flexmeasures/data/models/planning/tests/test_solver.py`),
and pass `flex_context={}` explicitly.

## Authentication failures in tests

If you see unexpected `401 Unauthorized` in tests:
- Check that the `requesting_user` fixture is used.
- Verify `patch_check_token` is applied (it should be automatic via conftest).
- Do not manually patch authentication mechanisms.
