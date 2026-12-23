"""Tests that a reporter keeps its data source across the migration spelling stored reporter configs in kebab-case (#2978)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

import flexmeasures
from flexmeasures.data.models.automations import Automation
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.reporting.pandas_reporter import PandasReporter
from flexmeasures.data.models.reporting.profit import ProfitOrLossReporter
from flexmeasures.data.models.time_series import Sensor, TimedBelief
from flexmeasures.data.services.data_sources import get_or_create_source
from flexmeasures.tests.utils import get_test_sensor

MIGRATION = (
    Path(flexmeasures.__file__).parent
    / "data/migrations/versions/2c845b27d1af_spell_reporter_configs_in_kebab_case.py"
)

# How these reporters spelled their config up to v1.1, written out here rather than taken from the migration.
SNAKE_CASE_SPELLING = {
    "required-input": "required_input",
    "required-output": "required_output",
    "df-input": "df_input",
    "df-output": "df_output",
    "skip-if-empty": "skip_if_empty",
    "consumption-price": "consumption_price_sensor",
    "production-price": "production_price_sensor",
    "loss-is-positive": "loss_is_positive",
}

# The ProfitOrLossReporter's prices, which were stored as a bare sensor ID up to v1.1, rather than as a sensor reference.
PRICES = ("consumption-price", "production-price")


def _in_snake_case(obj):
    """The same config, spelled as it was stored up to v1.1."""
    if isinstance(obj, dict):
        return {
            SNAKE_CASE_SPELLING.get(key, key): (
                value["sensor"] if key in PRICES else _in_snake_case(value)
            )
            for key, value in obj.items()
        }
    if isinstance(obj, list):
        return [_in_snake_case(value) for value in obj]
    return obj


@pytest.fixture
def migration(db):
    """The migration, running on the test database's connection."""
    spec = importlib.util.spec_from_file_location("kebab_case_migration", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.op = SimpleNamespace(get_bind=lambda: db.session.connection())
    return module


def _pandas_reporter(factor: float = 0.25) -> PandasReporter:
    return PandasReporter(
        config={
            "required-input": [{"name": "power", "unit": "kW"}],
            "required-output": [{"name": "energy", "unit": "kWh"}],
            "transformations": [
                {
                    "df-input": "power",
                    "df-output": "energy",
                    "method": "multiply",
                    "args": [factor],
                    "skip-if-empty": True,
                },
            ],
        }
    )


def _profit_reporter(db) -> ProfitOrLossReporter:
    epex_da = get_test_sensor(db)
    epex_da_production = db.session.execute(
        select(Sensor).filter(Sensor.name == "epex_da_production")
    ).scalar_one()
    return ProfitOrLossReporter(
        config={
            "consumption-price": {"sensor": epex_da.id},
            "production-price": {"sensor": epex_da_production.id},
            "loss-is-positive": True,
        }
    )


@pytest.mark.parametrize("reporter_name", ["PandasReporter", "ProfitOrLossReporter"])
def test_a_reporter_keeps_its_data_source_across_the_migration(
    reporter_name, migration, app, db, profit_report
):
    """A data source recorded with a snake_case config is found again by the same reporter after the migration, and spelled as before after a downgrade."""
    make_reporter = (
        _pandas_reporter
        if reporter_name == "PandasReporter"
        else lambda: _profit_reporter(db)
    )
    reporter = make_reporter()
    attributes = reporter.get_data_source_attributes()
    snake_case_attributes = _in_snake_case(attributes)
    assert snake_case_attributes != attributes, "Nothing to migrate in this config."
    if reporter_name == "ProfitOrLossReporter":
        assert snake_case_attributes["data_generator"]["config"] == {
            "consumption_price_sensor": reporter.input_sensors[0].id,
            "production_price_sensor": reporter.input_sensors[1].id,
            "loss_is_positive": True,
        }

    # The data source this reporter recorded under up to v1.1.
    old_source = get_or_create_source(
        **{**reporter.get_data_source_info(), "source_type": reporter.source_type},
        attributes=deepcopy(snake_case_attributes),
    )
    db.session.flush()

    migration.upgrade()
    db.session.expire_all()

    # The reporter finds its source again: the migrated config has the hash of a freshly dumped one.
    assert make_reporter().data_source.id == old_source.id
    migrated_source = db.session.get(DataSource, old_source.id)
    assert migrated_source.attributes == attributes
    assert migrated_source.attributes_hash == DataSource.hash_attributes(
        make_reporter().get_data_source_attributes()
    )

    migration.downgrade()
    db.session.expire_all()

    old_source = db.session.get(DataSource, old_source.id)
    assert old_source.attributes == snake_case_attributes
    assert old_source.attributes_hash == DataSource.hash_attributes(
        snake_case_attributes
    )


def test_a_price_reference_filtering_by_source_gets_a_data_source_of_its_own(
    migration, app, db, profit_report
):
    """A reporter whose price reference filters by source computes something else, so it does not record under the migrated source.

    And a downgrade leaves its source alone, as a bare sensor ID cannot say which sources to read.
    """
    # The data sources are shared within this module, and the test above leaves its own downgraded.
    migration.upgrade()
    db.session.expire_all()
    reporter = _profit_reporter(db)
    config = reporter.get_data_source_attributes()["data_generator"]["config"]
    filtering_config = deepcopy(config)
    filtering_config["consumption-price"]["exclude-source-types"] = ["forecaster"]
    filtering_reporter = ProfitOrLossReporter(config=filtering_config)
    filtering_attributes = filtering_reporter.get_data_source_attributes()
    assert filtering_attributes["data_generator"]["config"] == filtering_config

    assert filtering_reporter.data_source.id != reporter.data_source.id
    filtering_source_id = filtering_reporter.data_source.id
    db.session.flush()

    migration.downgrade()
    db.session.expire_all()

    filtering_source = db.session.get(DataSource, filtering_source_id)
    assert filtering_source.attributes == filtering_attributes
    assert filtering_source.attributes_hash == DataSource.hash_attributes(
        filtering_attributes
    )


def test_the_migration_leaves_the_data_sources_of_other_reporters_alone(
    migration, app, db
):
    """A plugin's reporter may know only the snake_case spelling, so its stored config is not renamed."""
    attributes = {"data_generator": {"config": {"required_input": [{"name": "a"}]}}}
    source = get_or_create_source(
        "PluginReporter",
        source_type="reporter",
        model="PluginReporter",
        attributes=deepcopy(attributes),
    )
    db.session.flush()

    migration.upgrade()
    db.session.expire_all()

    assert db.session.get(DataSource, source.id).attributes == attributes


def _record(db, source: DataSource, sensor: Sensor, days: list[int]):
    """Record a belief for each given day of December 2026, believed at the start of that day."""
    db.session.add_all(
        TimedBelief(
            event_start=datetime(2026, 12, day, tzinfo=timezone.utc),
            belief_horizon=timedelta(0),
            event_value=float(day),
            source=source,
            sensor=sensor,
        )
        for day in days
    )
    db.session.flush()


def _beliefs_per_source(
    db, sensor: Sensor, source_ids: list[int]
) -> dict[int, list[int]]:
    """The days recorded on the sensor by each of the given sources."""
    beliefs = db.session.scalars(
        select(TimedBelief).filter(
            TimedBelief.sensor_id == sensor.id,
            TimedBelief.source_id.in_(source_ids),
        )
    ).all()
    days: dict[int, list[int]] = {}
    for belief in beliefs:
        days.setdefault(belief.source_id, []).append(belief.event_start.day)
    return {source_id: sorted(d) for source_id, d in days.items()}


def test_a_data_source_recorded_by_the_new_code_before_the_migration_is_merged(
    migration, app, db, add_market_prices
):
    """A reporter that ran on the new code before the migration recorded under a kebab-case source, which the migrated source would clash with.

    The two are merged into the one that recorded most recently, which the reporter then finds.
    """
    reporter = _pandas_reporter(factor=0.5)
    sensor = get_test_sensor(db)
    old_source = get_or_create_source(
        **{**reporter.get_data_source_info(), "source_type": reporter.source_type},
        attributes=_in_snake_case(reporter.get_data_source_attributes()),
    )
    db.session.flush()
    _record(db, old_source, sensor, [1, 2])
    new_source = _pandas_reporter(factor=0.5).data_source
    db.session.flush()
    assert new_source.id != old_source.id
    _record(db, new_source, sensor, [2, 3])
    automation = Automation(
        asset=sensor.generic_asset,
        type="reporting",
        name="report recorded under the old source",
        cronstr="0 1 * * *",
        parameters={},
        generator_id=old_source.id,
    )
    db.session.add(automation)
    db.session.flush()
    old_id, new_id, automation_id = old_source.id, new_source.id, automation.id

    migration.upgrade()
    db.session.expire_all()

    assert db.session.get(DataSource, old_id) is None
    assert _pandas_reporter(factor=0.5).data_source.id == new_id
    # Day 2 was recorded by both, and the kept source's belief stays.
    assert _beliefs_per_source(db, sensor, [old_id, new_id]) == {new_id: [1, 2, 3]}
    assert db.session.get(Automation, automation_id).generator_id == new_id


def test_data_sources_identical_but_for_a_stale_hash_are_merged(
    migration, app, db, add_market_prices
):
    """Two sources holding the same snake_case config can exist where one has a hash its attributes no longer give, such as one written before hashes sorted keys.

    Recomputing their hashes would make them identical, so they are merged into the one that recorded most recently.
    """
    reporter = _pandas_reporter(factor=0.75)
    sensor = get_test_sensor(db)
    snake_case_attributes = _in_snake_case(reporter.get_data_source_attributes())
    source_info = {
        **reporter.get_data_source_info(),
        "source_type": reporter.source_type,
    }
    first_source = get_or_create_source(
        **source_info, attributes=deepcopy(snake_case_attributes)
    )
    db.session.flush()
    # The same source again, hashed as FlexMeasures did before hashes sorted keys.
    stale_hash = hashlib.sha256(
        json.dumps(snake_case_attributes).encode("utf-8")
    ).digest()
    assert stale_hash != DataSource.hash_attributes(snake_case_attributes)
    second_source = DataSource(
        name=source_info["source"],
        type=source_info["source_type"],
        model=source_info["model"],
        version=source_info.get("version"),
        attributes=deepcopy(snake_case_attributes),
    )
    second_source.attributes_hash = stale_hash
    db.session.add(second_source)
    db.session.flush()
    _record(db, first_source, sensor, [4])
    _record(db, second_source, sensor, [5])
    first_id, second_id = first_source.id, second_source.id

    migration.upgrade()
    db.session.expire_all()

    assert db.session.get(DataSource, first_id) is None
    assert _pandas_reporter(factor=0.75).data_source.id == second_id
    assert _beliefs_per_source(db, sensor, [first_id, second_id]) == {second_id: [4, 5]}


def test_data_sources_that_refer_to_merged_sources_alike_are_merged_too(
    migration, app, db, add_market_prices
):
    """Two data sources that differ only in which of two merged sources they refer to become identical once their references move to the kept source.

    Such as two scheduler sources whose recorded flex-context filters a price on either source.
    They are merged in a next round, rather than tripping the unique index on data sources.
    """
    reporter = _pandas_reporter(factor=0.9)
    sensor = get_test_sensor(db)
    old_source = get_or_create_source(
        **{**reporter.get_data_source_info(), "source_type": reporter.source_type},
        attributes=_in_snake_case(reporter.get_data_source_attributes()),
    )
    db.session.flush()
    _record(db, old_source, sensor, [6])
    new_source = _pandas_reporter(factor=0.9).data_source
    db.session.flush()
    _record(db, new_source, sensor, [7])
    schedulers = []
    for source, day in ((old_source, 8), (new_source, 9)):
        scheduler = get_or_create_source(
            "Seita",
            source_type="scheduler",
            model="StorageScheduler",
            attributes={
                "flex-context": {
                    "consumption-price": {"sensor": sensor.id, "sources": [source.id]}
                }
            },
        )
        db.session.flush()
        _record(db, scheduler, sensor, [day])
        schedulers.append(scheduler.id)
    new_id = new_source.id

    migration.upgrade()
    db.session.expire_all()

    assert db.session.get(DataSource, schedulers[0]) is None
    kept_scheduler = db.session.get(DataSource, schedulers[1])
    assert kept_scheduler.attributes["flex-context"]["consumption-price"][
        "sources"
    ] == [new_id]
    assert _beliefs_per_source(db, sensor, schedulers) == {schedulers[1]: [8, 9]}


def test_a_downgrade_merges_data_sources_that_snake_case_makes_identical(
    migration, app, db, add_market_prices
):
    """A reporter that ran on the previous code after the upgrade recorded under a snake_case source of its own, which the downgraded source would clash with.

    The two are merged into the one that recorded most recently, which the previous code then finds.
    """
    reporter = _pandas_reporter(factor=0.95)
    sensor = get_test_sensor(db)
    snake_case_attributes = _in_snake_case(reporter.get_data_source_attributes())
    source_info = {
        **reporter.get_data_source_info(),
        "source_type": reporter.source_type,
    }
    migrated_source = get_or_create_source(
        **source_info, attributes=deepcopy(snake_case_attributes)
    )
    db.session.flush()
    _record(db, migrated_source, sensor, [10, 11])
    migration.upgrade()
    db.session.expire_all()
    previous_code_source = get_or_create_source(
        **source_info, attributes=deepcopy(snake_case_attributes)
    )
    db.session.flush()
    assert previous_code_source.id != migrated_source.id
    _record(db, previous_code_source, sensor, [11, 12])
    migrated_id, previous_id = migrated_source.id, previous_code_source.id

    migration.downgrade()
    db.session.expire_all()

    assert db.session.get(DataSource, migrated_id) is None
    kept_source = db.session.get(DataSource, previous_id)
    assert kept_source.attributes == snake_case_attributes
    assert kept_source.attributes_hash == DataSource.hash_attributes(
        snake_case_attributes
    )
    assert _beliefs_per_source(db, sensor, [migrated_id, previous_id]) == {
        previous_id: [10, 11, 12]
    }
