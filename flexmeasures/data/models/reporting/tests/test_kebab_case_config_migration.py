"""Tests that a reporter keeps its data source across the migration spelling stored reporter configs in kebab-case (#2978)."""

from __future__ import annotations

import importlib.util
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

import flexmeasures
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.reporting.pandas_reporter import PandasReporter
from flexmeasures.data.models.reporting.profit import ProfitOrLossReporter
from flexmeasures.data.models.time_series import Sensor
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


def _pandas_reporter() -> PandasReporter:
    return PandasReporter(
        config={
            "required-input": [{"name": "power", "unit": "kW"}],
            "required-output": [{"name": "energy", "unit": "kWh"}],
            "transformations": [
                {
                    "df-input": "power",
                    "df-output": "energy",
                    "method": "multiply",
                    "args": [0.25],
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
