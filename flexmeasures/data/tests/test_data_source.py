from __future__ import annotations

import pytest
import time
from contextlib import contextmanager
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from pytz import UTC

import numpy as np
import pandas as pd
import timely_beliefs as tb
from sqlalchemy import false, select, text
from sqlalchemy.exc import IntegrityError

from flexmeasures.data.models.data_sources import (
    DATA_SOURCE_UNIQUE_INDEX,
    attributes_variant,
    keep_latest_version,
    DataSource,
)
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.forecasting import Forecaster
from flexmeasures.data.models.reporting import Reporter
from flexmeasures.data.models.reporting.aggregator import AggregatorReporter
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.services.data_sources import get_data_generator


def test_get_reporter_from_source(db, app, test_reporter, add_nearby_weather_sensors):

    reporter = test_reporter.data_generator

    reporter_sensor = add_nearby_weather_sensors.get("farther_temperature")

    assert isinstance(reporter, Reporter)
    assert reporter.__class__.__name__ == "TestReporter"

    res = reporter.compute(
        input=[{"sensor": reporter_sensor}],
        output=[{"sensor": reporter_sensor}],
        start=datetime(2023, 1, 1, tzinfo=UTC),
        end=datetime(2023, 1, 2, tzinfo=UTC),
    )[0]["data"]

    assert res.lineage.sources[0] == reporter.data_source

    with pytest.raises((AttributeError, TypeError)):
        # Marshmallow 3.x
        #   AttributeError: 'str' object has no attribute 'isoformat'. Did you mean: 'format'?
        # Marshmallow 4.x
        #   TypeError: descriptor 'isoformat' for 'datetime.datetime' objects doesn't apply to a 'str' object
        reporter.compute(
            input=[{"sensor": reporter_sensor}],
            output=[{"sensor": reporter_sensor}],
            start=datetime(2023, 1, 1, tzinfo=UTC),
            end="not a date",
        )


def test_data_source(db, app, test_reporter):
    # get TestReporter class from the data_generators registry
    TestReporter = app.data_generators["reporter"].get("TestReporter")

    reporter1 = TestReporter(config={"a": "1"})

    db.session.add(reporter1.data_source)

    reporter2 = TestReporter(config={"a": "1"})

    # reporter1 and reporter2 have the same data_source because they share the same config
    assert reporter1.data_source == reporter2.data_source
    assert reporter1.data_source.attributes.get("data_generator").get(
        "config"
    ) == reporter2.data_source.attributes.get("data_generator").get("config")

    reporter3 = TestReporter(config={"a": "2"})

    # reporter3 and reporter2 have different data sources because they have different config values
    assert reporter3.data_source != reporter2.data_source
    assert reporter3.data_source.attributes.get("data_generator").get(
        "config"
    ) != reporter2.data_source.attributes.get("data_generator").get("config")

    # recreate reporter3 from its data source
    reporter4 = reporter3.data_source.data_generator

    # check that reporter3 and reporter4 share the same config values
    assert reporter4._config == reporter3._config


def test_data_generator_save_config(db, app, test_reporter, add_nearby_weather_sensors):
    TestReporter = app.data_generators["reporter"].get("TestReporter")

    reporter_sensor = add_nearby_weather_sensors.get("farther_temperature")

    reporter = TestReporter(config={"a": "1"})

    res = reporter.compute(
        input=[{"sensor": reporter_sensor}],
        output=[{"sensor": reporter_sensor}],
        start=datetime(2023, 1, 1, tzinfo=UTC),
        end=datetime(2023, 1, 2, tzinfo=UTC),
    )[0]["data"]

    assert res.lineage.sources[0].attributes.get("data_generator").get("config") == {
        "a": "1"
    }

    reporter = TestReporter(config={"a": "1"}, save_config=False)

    res = reporter.compute(
        input=[{"sensor": reporter_sensor}],
        output=[{"sensor": reporter_sensor}],
        start=datetime(2023, 1, 1, tzinfo=UTC),
        end=datetime(2023, 1, 2, tzinfo=UTC),
    )[0]["data"]

    # check that the data_generator is not saving the config in the data_source attributes
    assert res.lineage.sources[0].attributes.get("data_generator") == dict()


def test_data_generator_save_parameters(
    db, app, test_reporter, add_nearby_weather_sensors
):
    TestReporter = app.data_generators["reporter"].get("TestReporter")

    reporter_sensor = add_nearby_weather_sensors.get("farther_temperature")

    reporter = TestReporter(config={"a": "1"}, save_parameters=True)

    parameters = {
        "input": [{"sensor": reporter_sensor.id}],
        "output": [{"sensor": reporter_sensor.id}],
        "start": "2023-01-01T00:00:00+00:00",
        "end": "2023-01-02T00:00:00+00:00",
        "b": "test",
    }

    parameters_without_start_end = {
        "input": [{"sensor": reporter_sensor.id}],
        "output": [{"sensor": reporter_sensor.id}],
        "b": "test",
    }

    res = reporter.compute(parameters=parameters)[0]["data"]

    assert res.lineage.sources[0].attributes.get("data_generator").get("config") == {
        "a": "1"
    }

    assert (
        res.lineage.sources[0].attributes.get("data_generator").get("parameters")
        == parameters_without_start_end
    )

    dg2 = reporter.data_source.data_generator

    parameters_2 = {
        "start": "2023-01-01T10:00:00+00:00",
        "end": "2023-01-02T00:00:00+00:00",
        "b": "test2",
    }

    res = dg2.compute(parameters=parameters_2)[0]["data"]

    # check that compute gets data stored in the DB (i.e. `input`/`output`) and updated data
    # from the method call (e.g. field `b``)
    assert dg2._parameters["b"] == parameters_2["b"]
    assert dg2._parameters["start"].isoformat() == parameters_2["start"]


@pytest.mark.parametrize(
    "window",
    [
        {
            "event-starts-after": "2023-01-01T06:00:00+00:00",
            "event-ends-before": "2023-01-01T18:00:00+00:00",
            "prior": "2023-01-02T00:00:00+00:00",
        },
        {
            "event_starts_after": "2023-01-01T06:00:00+00:00",
            "event_ends_before": "2023-01-01T18:00:00+00:00",
            "belief_time": "2023-01-02T00:00:00+00:00",
        },
    ],
    ids=["kebab-case", "snake_case"],
)
def test_data_generator_save_parameters_leaves_out_each_inputs_window(
    db, app, test_reporter, add_nearby_weather_sensors, window
):
    """An input's window changes from run to run, so it stays off the data source, which would otherwise differ per run."""
    TestReporter = app.data_generators["reporter"].get("TestReporter")
    sensor = add_nearby_weather_sensors.get("farther_temperature")
    reporter = TestReporter(config={"a": "1"}, save_parameters=True)

    res = reporter.compute(
        parameters={
            "input": [{"sensor": sensor.id, "source-types": ["forecaster"], **window}],
            "output": [{"sensor": sensor.id}],
            "start": "2023-01-01T00:00:00+00:00",
            "end": "2023-01-02T00:00:00+00:00",
        }
    )[0]["data"]

    saved = res.lineage.sources[0].attributes["data_generator"]["parameters"]
    assert saved["input"] == [{"sensor": sensor.id, "source-types": ["forecaster"]}]


@pytest.mark.parametrize(
    "source_type, expected_type, expected_display_type",
    [
        ("forecaster", "forecaster", "forecaster"),
        ("forecasting script", "forecaster", "forecaster"),
        ("scheduler", "scheduler", "scheduler"),
        ("scheduling script", "scheduler", "scheduler"),
        ("reporter", "other", "reporter"),
        ("demo script", "other", "demo script"),
        ("", "other", "other"),
    ],
)
def test_data_source_as_dict_keeps_raw_and_display_type(
    source_type: str, expected_type: str, expected_display_type: str
):
    source = DataSource(
        name="FlexMeasures",
        type=source_type,
        model="PandasReporter",
        version="1",
    )

    source_dict = source.as_dict

    assert source_dict["model"] == "PandasReporter"
    assert source_dict["type"] == expected_type
    assert source_dict["raw_type"] == source_type
    assert source_dict["display_type"] == expected_display_type
    assert source_dict["version"] == "1"


def test_keep_last_version():
    s1 = DataSource(
        id=1, name="s1", model="model 1", type="forecaster", version="0.1.0"
    )
    s2 = DataSource(id=2, name="s1", model="model 1", type="forecaster")
    s3 = DataSource(id=3, name="s1", model="model 2", type="forecaster")
    # not a data generator's type: a data generator's types don't split its family (see `source_family`), other types do
    s4 = DataSource(id=4, name="s1", model="model 2", type="script")
    s5 = DataSource(id=5, name="s1", model="model 2", type="script")

    def create_dummy_frame(sources: list[DataSource]) -> tb.BeliefsDataFrame:
        sensor = tb.Sensor("A")
        beliefs = [
            tb.TimedBelief(
                sensor=sensor,
                event_start=datetime(2023, 1, 1, tzinfo=UTC),
                belief_time=datetime(2023, 1, 1, tzinfo=UTC),
                event_value=1,
                source=s,
            )
            for s in sources
        ]
        bdf = tb.BeliefsDataFrame(beliefs)
        bdf["source.name"] = (
            bdf.index.get_level_values("source").map(lambda x: x.name).values
        )
        bdf["source.model"] = (
            bdf.index.get_level_values("source").map(lambda x: x.model).values
        )
        bdf["source.type"] = (
            bdf.index.get_level_values("source").map(lambda x: x.type).values
        )
        bdf["source.version"] = (
            bdf.index.get_level_values("source").map(lambda x: x.version).values
        )
        return bdf

    # the data source with no version is assumed to have version 0.0.0
    bdf = create_dummy_frame([s1, s2])
    np.testing.assert_array_equal(keep_latest_version(bdf).sources, [s1])

    # sources with different models are preserved
    bdf = create_dummy_frame([s1, s2, s3])
    np.testing.assert_array_equal(keep_latest_version(bdf).sources, [s1, s3])

    # two sources with the same model but different types
    bdf = create_dummy_frame([s3, s4])
    np.testing.assert_array_equal(keep_latest_version(bdf).sources, [s3, s4])
    # also check the reverse order
    bdf = bdf.sort_index(level="source", ascending=False, sort_remaining=False)
    np.testing.assert_array_equal(
        keep_latest_version(bdf).sources,
        [s4, s3],
        "Expected the original order of the data sources to be respected.",
    )

    # two sources with only different IDs (for instance, when they just differ by their data_generator_config)
    bdf = create_dummy_frame([s4, s5])
    np.testing.assert_array_equal(keep_latest_version(bdf).sources, [s5])
    # also check the reverse order
    bdf = bdf.sort_index(level="source", ascending=False, sort_remaining=False)
    np.testing.assert_array_equal(keep_latest_version(bdf).sources, [s5])

    # repeated source
    bdf = create_dummy_frame([s1, s1])
    np.testing.assert_array_equal(keep_latest_version(bdf).sources, [s1])


def test_keep_latest_version_prefers_a_complete_aggregate_of_the_same_belief_time():
    """A complete aggregate replaces a partial one recorded with the same belief time, also where every belief is kept, as on a sensor's chart.

    The partial source tends to have the higher id, since a report creates its complete source first.
    """
    sensor = tb.Sensor("aggregate", event_resolution=timedelta(hours=1))
    complete = DataSource(
        name="Seita", model="AggregatorReporter", type="reporter", id=1
    )
    partial = DataSource(
        name="Seita",
        model="AggregatorReporter",
        type="reporter",
        id=2,
        attributes={"data_generator": {"config": {"missing-members": [3]}}},
    )
    bdf = tb.BeliefsDataFrame(
        [
            tb.TimedBelief(
                sensor=sensor,
                source=source,
                event_start="2026-07-01T10:00+00",
                belief_horizon="PT0H",
                event_value=value,
            )
            for source, value in ((partial, 0.16), (complete, 0.12))
        ]
    )
    for one_deterministic in (False, True):
        kept = keep_latest_version(
            bdf, one_deterministic_belief_per_event=one_deterministic
        )
        assert list(kept.sources) == [complete]
        assert kept["event_value"].values == pytest.approx([0.12])


def test_keep_latest_version_treats_a_reporter_saving_under_several_types_as_one_source():
    """A complete aggregate saved as a forecast replaces a partial one saved as a report by the same reporter, with the same belief time."""
    sensor = tb.Sensor("aggregate", event_resolution=timedelta(hours=1))
    complete = DataSource(
        name="Seita", model="AggregatorReporter", type="forecaster", id=1
    )
    partial = DataSource(
        name="Seita",
        model="AggregatorReporter",
        type="reporter",
        id=2,
        attributes={"data_generator": {"config": {"missing-members": [3]}}},
    )
    bdf = tb.BeliefsDataFrame(
        [
            tb.TimedBelief(
                sensor=sensor,
                source=source,
                event_start="2026-07-01T10:00+00",
                belief_horizon="PT0H",
                event_value=value,
            )
            for source, value in ((partial, 0.16), (complete, 0.12))
        ]
    )
    for one_deterministic in (False, True):
        kept = keep_latest_version(
            bdf, one_deterministic_belief_per_event=one_deterministic
        )
        assert list(kept.sources) == [complete]


def test_keep_latest_version_keeps_sources_differing_only_by_attributes():
    """Sources that share a name, type, model and version, but record different attributes, are not versions of one another.

    Each keeps its data, rather than the one with the highest id hiding the others.
    Versions are still compared within one set of attributes, and a partial aggregate of one still gives way to its complete aggregate.
    """
    sensor = tb.Sensor("schedule", event_resolution=timedelta(hours=1))

    def scheduler(id: int, version: str, attributes: dict | None = None):
        return DataSource(
            id=id,
            name="Seita",
            model="CommunityScheduler",
            type="scheduler",
            version=version,
            attributes=attributes,
        )

    plain = scheduler(1, "2.4.0")
    run_a = scheduler(2, "2.4.0", {"data_generator": {"parameters": {"run": "a"}}})
    run_b = scheduler(3, "2.4.0", {"data_generator": {"parameters": {"run": "b"}}})
    run_a_old = scheduler(4, "2.3.0", {"data_generator": {"parameters": {"run": "a"}}})
    run_b_partial = scheduler(
        5,
        "2.4.0",
        {
            "data_generator": {
                "parameters": {"run": "b"},
                "config": {"missing-members": [3]},
            }
        },
    )
    bdf = tb.BeliefsDataFrame(
        [
            tb.TimedBelief(
                sensor=sensor,
                source=source,
                event_start="2022-12-01T23:30+00",
                belief_horizon="PT0H",
                event_value=value,
            )
            for value, source in enumerate(
                (plain, run_a, run_b, run_a_old, run_b_partial)
            )
        ]
    )
    for one_deterministic in (False, True):
        kept = keep_latest_version(
            bdf, one_deterministic_belief_per_event=one_deterministic
        )
        assert set(kept.sources) == {plain, run_a, run_b}


def test_attributes_variant_leaves_out_only_the_missing_members():
    complete = DataSource(name="Seita", type="reporter")
    partial = DataSource(
        name="Seita",
        type="reporter",
        attributes={"data_generator": {"config": {"missing-members": [3]}}},
    )
    other_config = DataSource(
        name="Seita",
        type="reporter",
        attributes={"data_generator": {"config": {"resolved-members": [1, 2]}}},
    )
    assert attributes_variant(partial) == attributes_variant(complete)
    assert attributes_variant(other_config) != attributes_variant(complete)
    # Working out the variant leaves the source's own attributes alone
    assert partial.missing_members == [3]


def test_keep_latest_version_preserves_probabilistic_splits():
    sensor = tb.Sensor("X", event_resolution=timedelta(hours=1))
    s1v1 = DataSource(name="s1", model="model 1", type="forecaster", version="0.1.0")
    s1v2 = DataSource(name="s1", model="model 1", type="forecaster", version="0.2.0")
    # Two probabilistic splits for the same event
    event_start = "2025-10-15T14:00:00+02"
    h = "PT1H"

    def create_bdf(probabilistic_values: list[tuple[float, float]], source: DataSource):
        return tb.BeliefsDataFrame(
            [
                tb.TimedBelief(
                    sensor=sensor,
                    source=source,
                    event_start=event_start,
                    belief_horizon=h,
                    cp=cp,
                    event_value=v,
                )
                for cp, v in probabilistic_values
            ]
        )

    bdf_1 = create_bdf([(0.3, 10.0), (0.7, 20.0)], s1v1)
    # We expect to keep *both* splits (or at least both until further resolution)
    kept = keep_latest_version(bdf_1, one_deterministic_belief_per_event=False)
    # Check that both cumulative probabilities remain
    probs = set(kept.index.get_level_values("cumulative_probability").tolist())
    assert probs == {0.3, 0.7}
    # Also check that two rows survived
    assert len(kept) == 2

    bdf_2 = create_bdf([(0.1, 5.0), (0.5, 16.0), (0.7, 20.2), (0.9, 20.2)], s1v2)
    bdf = pd.concat([bdf_1, bdf_2])
    kept = keep_latest_version(bdf, one_deterministic_belief_per_event=False)
    probs = set(kept.index.get_level_values("cumulative_probability").tolist())
    assert probs == {0.1, 0.5, 0.7, 0.9}  # no more 0.3
    assert len(kept) == 4


def test_get_or_create_source_stable_under_key_order(db, app):
    """get_or_create_source must return the same row regardless of dict key insertion order.

    PostgreSQL JSONB normalises JSON object keys to alphabetical order on every
    round-trip, so a dict like ``{"z": 1, "a": 2}`` comes back as ``{"a": 2, "z": 1}``.
    Before the fix, ``hash_attributes`` used ``json.dumps`` *without* ``sort_keys``,
    meaning the hash of the original dict and the hash of the JSONB-reloaded dict
    differed.  ``get_or_create_source`` then failed to find the existing row and
    silently inserted a duplicate, giving the new row a different ID.  The forecasting
    pipeline stored beliefs under the new ID while the job meta still held the original
    ID, so ``GET /sensors/{id}/forecasts/{uuid}`` returned 400 even though the
    forecasts were present in the database.
    """
    from flexmeasures.data.services.data_sources import get_or_create_source

    # Insert with keys in non-alphabetical insertion order
    attrs_python_order = {"z_last": "value_z", "a_first": "value_a"}
    source_original = get_or_create_source(
        "test-hash-stability",
        source_type="forecaster",
        attributes=attrs_python_order,
    )
    original_id = source_original.id

    # Simulate a JSONB round-trip: PostgreSQL returns keys in alphabetical order
    attrs_jsonb_order = {"a_first": "value_a", "z_last": "value_z"}

    # Before the fix this would create a *new* DataSource with a different ID
    source_via_jsonb = get_or_create_source(
        "test-hash-stability",
        source_type="forecaster",
        attributes=attrs_jsonb_order,
    )

    assert source_via_jsonb.id == original_id, (
        "get_or_create_source created a duplicate DataSource when the same "
        "attributes were supplied in a different key order (as PostgreSQL JSONB "
        "would return them).  Ensure DataSource.hash_attributes uses sort_keys=True."
    )


SCHEDULER_SOURCE_FIELDS = dict(
    type="scheduler",
    model="StorageScheduler",
    version="1",
    attributes={"data_generator": {"config": {}}},
)


def test_duplicate_sources_without_user_or_account_are_refused(db, app):
    """The database must refuse a second identical source, also when the source has no user or account.

    The unique constraint on data sources used to treat those NULL IDs as distinct,
    so concurrent calls to get_or_create_source could each insert the same source,
    after which every lookup failed with MultipleResultsFound (#2611).
    """
    identity = dict(name="test-refused-duplicate-source", **SCHEDULER_SOURCE_FIELDS)
    db.session.add(DataSource(**identity))
    db.session.flush()

    with pytest.raises(IntegrityError, match="data_source_identity_idx"):
        with db.session.begin_nested():
            db.session.add(DataSource(**identity))


def test_a_lookup_leaving_out_the_version_takes_the_oldest_matching_source(db, app):
    """A lookup that leaves out a source's model, version or attributes matches any of them, so it may find several distinct sources.

    The unique index only rules out two sources that agree on all of them,
    so such a lookup takes the oldest match rather than fail, as `flexmeasures add beliefs --source <name>` does.
    """
    from flexmeasures.data.services.data_sources import get_or_create_source

    oldest = DataSource(name="test-versioned-script", type="CLI script", version="1")
    db.session.add(oldest)
    db.session.flush()
    db.session.add(
        DataSource(name="test-versioned-script", type="CLI script", version="2")
    )
    db.session.flush()

    source = get_or_create_source("test-versioned-script", source_type="CLI script")

    assert source.id == oldest.id


def test_get_data_source_finds_a_source_with_an_empty_model_and_version(db, app):
    """A script's source with an empty model and version is the one it asks for when it names neither.

    The unique index counts an empty model or version as equal to none,
    so the migration merging duplicates may keep a source with empty ones, which a lookup for none has to find,
    rather than insert a source the index refuses.
    """
    from flexmeasures.data.utils import get_data_source

    existing = DataSource(
        name="test-script-source", type="script", model="", version=""
    )
    db.session.add(existing)
    db.session.flush()

    assert get_data_source("test-script-source").id == existing.id


def test_get_data_source_takes_the_source_without_attributes(db, app):
    """A sibling recording attributes under the same name, model, version and type is a different source.

    Finding it as well would leave two sources where one was expected.
    """
    from flexmeasures.data.utils import get_data_source

    sibling = DataSource(
        name="test-script-source",
        type="scheduler",
        model="CommunityScheduler",
        version="2.4.0",
        attributes={"data_generator": {"parameters": {"run": "a"}}},
    )
    db.session.add(sibling)
    db.session.flush()

    # Only the sibling exists, so a source without attributes is created next to it
    created = get_data_source(
        "test-script-source",
        data_source_model="CommunityScheduler",
        data_source_version="2.4.0",
        data_source_type="scheduler",
    )
    assert created.id not in (None, sibling.id)
    assert created.attributes_hash is None

    # Now both exist, and the one without attributes is found
    found = get_data_source(
        "test-script-source",
        data_source_model="CommunityScheduler",
        data_source_version="2.4.0",
        data_source_type="scheduler",
    )
    assert found.id == created.id


def test_get_or_create_source_finds_a_source_without_a_model_and_version_when_asked_for_empty_ones(
    db, app
):
    """The unique index counts an empty model or version as equal to none, so a lookup for empty ones has to find a source with none.

    Otherwise the source would go unfound, and inserting another would be refused by the index.
    """
    from flexmeasures.data.services.data_sources import get_or_create_source

    existing = DataSource(name="test-script-source-without-model", type="script")
    db.session.add(existing)
    db.session.flush()
    assert existing.model is None and existing.version is None

    assert (
        get_or_create_source(
            "test-script-source-without-model",
            source_type="script",
            model="",
            version="",
        ).id
        == existing.id
    )


def test_get_or_create_source_recovers_from_losing_the_race(db, app, monkeypatch):
    """get_or_create_source must use the source another transaction inserted since it looked one up, rather than fail.

    The first lookup is made to miss an existing source, as it would when another transaction inserts it concurrently.
    """
    from flexmeasures.data.services.data_sources import get_or_create_source

    identity = dict(name="test-racing-source", **SCHEDULER_SOURCE_FIELDS)
    existing = DataSource(**identity)
    db.session.add(existing)
    db.session.flush()

    execute = db.session.execute
    lookups = []

    def miss_first_lookup(statement, *args, **kwargs):
        if not lookups:
            lookups.append(statement)
            return execute(select(DataSource).where(false()))
        return execute(statement, *args, **kwargs)

    monkeypatch.setattr(db.session, "execute", miss_first_lookup)
    source = get_or_create_source(
        identity["name"],
        source_type=identity["type"],
        model=identity["model"],
        version=identity["version"],
        attributes=identity["attributes"],
    )

    assert lookups, "the lookup was not made to miss"
    assert source.id == existing.id


def test_add_and_flush_source_reraises_other_integrity_errors(db, app, monkeypatch):
    """Only a lost race to insert the same source is recovered from, so that other integrity errors surface as they are."""
    from flexmeasures.data.services.data_sources import add_and_flush_source

    class OtherConstraintViolation(Exception):
        diag = SimpleNamespace(constraint_name="some_other_key")

    @contextmanager
    def violate_other_constraint():
        raise IntegrityError("INSERT ...", {}, OtherConstraintViolation())
        yield

    monkeypatch.setattr(db.session, "begin_nested", violate_other_constraint)
    with pytest.raises(IntegrityError, match="OtherConstraintViolation"):
        add_and_flush_source(
            DataSource(
                name="test-source-violating-another-constraint", type="scheduler"
            ),
            select(DataSource).where(false()),
        )


def test_add_and_flush_source_reraises_when_no_source_was_inserted(
    db, app, monkeypatch
):
    """A violation of the unique index that the lookup cannot resolve must surface, rather than return nothing.

    That would mean the lookup does not match the index after all.
    """
    from flexmeasures.data.services.data_sources import add_and_flush_source

    class IdentityIndexViolation(Exception):
        diag = SimpleNamespace(constraint_name=DATA_SOURCE_UNIQUE_INDEX)

    @contextmanager
    def violate_identity_index():
        raise IntegrityError("INSERT ...", {}, IdentityIndexViolation())
        yield

    monkeypatch.setattr(db.session, "begin_nested", violate_identity_index)
    with pytest.raises(IntegrityError, match="IdentityIndexViolation"):
        add_and_flush_source(
            DataSource(name="test-unresolvable-source", type="scheduler"),
            select(DataSource).where(false()),
        )


def test_get_data_source_recovers_from_losing_the_race(db, app, monkeypatch):
    """get_data_source must use the source another transaction inserted since it looked one up, rather than fail."""
    from flexmeasures.data.utils import get_data_source

    existing = DataSource(name="test-racing-script", type="script", model="M")
    db.session.add(existing)
    db.session.flush()

    execute = db.session.execute
    lookups = []

    def miss_first_lookup(statement, *args, **kwargs):
        if not lookups:
            lookups.append(statement)
            return execute(select(DataSource).where(false()))
        return execute(statement, *args, **kwargs)

    monkeypatch.setattr(db.session, "execute", miss_first_lookup)
    source = get_data_source("test-racing-script", data_source_model="M")

    assert lookups, "the lookup was not made to miss"
    assert source.id == existing.id


@pytest.mark.parametrize(
    "value, expected",
    [
        ({"consumption-price": {"sensor": 1, "sources": [3, 4]}}, {3, 4}),
        ([{"sensor": 1, "source": 5}, {"sensor": 2, "user_source_ids": [6]}], {5, 6}),
        ([{"sensor": 2, "user-source-ids": [6, 11]}], {6, 11}),
        ({"data_source_id": 10, "parameters": {}}, {10}),
        ({"data_source_id": True}, set()),
        # a "source" key only holds a source ID next to a "sensor" key
        ({"source": 7}, set()),
        ({"sensor": 1, "sources": [True, "8"]}, set()),
        ({"nested": [{"deeper": {"sensor": 1, "sources": [9]}}]}, {9}),
    ],
)
def test_find_referenced_source_ids(value, expected):
    from flexmeasures.data.services.data_sources import find_referenced_source_ids

    assert find_referenced_source_ids(value) == expected


def test_sensor_data_sources_and_data_source_sensors_load_fast(db, app):
    """Both Sensor.data_sources and DataSource.sensors must stay fast on large tables.

    A previous ORM relationship implementation issued a single JOIN across the full timed_belief table to load either accessor, so its cost grows linearly with the number of belief rows.
    The property implementation instead performs an index-only scan for distinct IDs first, then a tiny primary-key lookup,
    keeping cost proportional to the number of sources/sensors rather than beliefs.

    This test guards bounds on the wall-clock time of both accessors.
    Specifically, the test inserts 100 000 belief rows for one sensor / one source, then asserts both accessors return in under 100 ms.
    That threshold is comfortably met by the two-step subquery but exceeded by the ORM join on any ordinary database server.

    Measured before #2151 (ORM relationship):
        Sensor.data_sources: ~725 ms  →  FAILS
        DataSource.sensors: ~1000 ms  →  FAILS

    Measured after #2151 (two-step subquery property):
        Sensor.data_sources: ~13 ms  →  PASSES
        DataSource.sensors:  ~15 ms  →  PASSES
    """
    THRESHOLD_S = 0.100  # 100 ms — passes with subquery property, fails with ORM join
    N_BELIEFS = 100_000

    # --- minimal schema objects ------------------------------------------------
    asset_type = GenericAssetType(name="perf_test_type")
    db.session.add(asset_type)
    db.session.flush()

    asset = GenericAsset(name="perf_test_asset", generic_asset_type=asset_type)
    db.session.add(asset)
    db.session.flush()

    sensor = Sensor(
        name="perf_test_sensor",
        generic_asset=asset,
        unit="MW",
        event_resolution=timedelta(minutes=15),
    )
    db.session.add(sensor)
    db.session.flush()

    source = DataSource(name="perf_test_source", type="demo script")
    db.session.add(source)
    db.session.flush()

    # --- insert 100 000 belief rows with one server-side statement -------------
    # (shipping the rows through executemany costs seconds, generate_series costs milliseconds)
    base_dt = datetime(2020, 1, 1, tzinfo=timezone.utc)
    db.session.execute(
        text(
            "INSERT INTO timed_belief"
            " (sensor_id, source_id, event_start, belief_horizon, cumulative_probability, event_value)"
            " SELECT :sensor_id, :source_id, :base_dt + i * interval '15 minutes', interval '0', 0.5, i::float"
            " FROM generate_series(0, :n - 1) AS i"
        ),
        {
            "sensor_id": sensor.id,
            "source_id": source.id,
            "base_dt": base_dt,
            "n": N_BELIEFS,
        },
    )
    db.session.flush()

    # --- Sensor.data_sources ---------------------------------------------------
    db.session.expire_all()
    t0 = time.perf_counter()
    sources = sensor.data_sources
    elapsed_sensor_data_sources = time.perf_counter() - t0

    assert isinstance(sources, list)
    assert len(sources) == 1
    print(
        f"\nSensor.data_sources ({N_BELIEFS:,} beliefs): "
        f"{elapsed_sensor_data_sources * 1000:.1f} ms"
    )

    # --- DataSource.sensors ----------------------------------------------------
    db.session.expire_all()
    t0 = time.perf_counter()
    sensors = source.sensors
    elapsed_data_source_sensors = time.perf_counter() - t0

    assert isinstance(sensors, list)
    assert len(sensors) == 1
    print(
        f"DataSource.sensors ({N_BELIEFS:,} beliefs): "
        f"{elapsed_data_source_sensors * 1000:.1f} ms"
    )

    assert elapsed_sensor_data_sources < THRESHOLD_S, (
        f"Sensor.data_sources took {elapsed_sensor_data_sources * 1000:.1f} ms "
        f"(limit {THRESHOLD_S * 1000:.0f} ms) — use the two-step subquery property"
    )
    assert elapsed_data_source_sensors < THRESHOLD_S, (
        f"DataSource.sensors took {elapsed_data_source_sensors * 1000:.1f} ms "
        f"(limit {THRESHOLD_S * 1000:.0f} ms) — use the two-step subquery property"
    )


def test_keep_latest_version_equivalence():
    """Compare keep_latest_version against a naive per-row reference implementation."""
    from packaging.version import Version

    def naive_keep_latest_version(
        bdf: tb.BeliefsDataFrame, one_deterministic_belief_per_event: bool
    ) -> tb.BeliefsDataFrame:
        bdf = bdf.loc[~bdf.index.duplicated(keep="first"), :]
        names = list(bdf.index.names)
        event_level = names.index("event_start")
        belief_level = names.index("belief_time")
        source_level = names.index("source")

        def group_key(index_tuple):
            source = index_tuple[source_level]
            key = (
                index_tuple[event_level],
                source.name,
                source.type,
                source.model,
                attributes_variant(source),
            )
            if not one_deterministic_belief_per_event:
                key += (index_tuple[belief_level],)
            return key

        winners: dict = {}
        for index_tuple in bdf.index:
            source = index_tuple[source_level]
            key = group_key(index_tuple)
            incumbent = winners.get(key)
            if incumbent is None or (
                Version(source.version or "0.0.0"),
                not source.missing_members,
                source.id if source.id is not None else -1,
            ) > (
                Version(incumbent.version or "0.0.0"),
                not incumbent.missing_members,
                incumbent.id if incumbent.id is not None else -1,
            ):
                winners[key] = source
        mask = [
            index_tuple[source_level] is winners[group_key(index_tuple)]
            for index_tuple in bdf.index
        ]
        return bdf[mask]

    rng = np.random.default_rng(42)
    sensor = tb.Sensor("equivalence sensor", event_resolution=timedelta(hours=1))
    sources = [
        DataSource(
            id=i + 1 if rng.random() > 0.2 else None,
            name=rng.choice(["s1", "s2"]),
            model=rng.choice(["model 1", "model 2"]),
            type=rng.choice(["forecaster", "scheduler"]),
            version=rng.choice([None, "0.1.0", "0.2.0", "1.0.0"]),
        )
        for i in range(6)
    ]
    # a sibling of each recording other attributes, which is a different source
    sources += [
        DataSource(
            id=source.id + 6 if source.id is not None else None,
            name=source.name,
            model=source.model,
            type=source.type,
            version=source.version,
            attributes={"data_generator": {"parameters": {"run": "b"}}},
        )
        for source in sources
    ]
    # a partial aggregate of each, which ranks behind it despite its higher id
    sources += [
        DataSource(
            id=source.id + 12 if source.id is not None else None,
            name=source.name,
            model=source.model,
            type=source.type,
            version=source.version,
            attributes={
                "data_generator": {
                    **(source.attributes or {}).get("data_generator", {}),
                    "config": {"missing-members": [3]},
                }
            },
        )
        for source in sources
    ]
    event_starts = pd.date_range("2025-01-01", periods=5, freq="1h", tz="UTC")
    belief_times = pd.date_range("2024-12-31", periods=3, freq="1h", tz="UTC")

    for trial in range(10):
        beliefs = []
        for _ in range(rng.integers(2, 20)):
            source = sources[rng.integers(len(sources))]
            cps = [(0.5, float(rng.random()))]
            if rng.random() > 0.7:
                cps = [(0.3, float(rng.random())), (0.7, float(rng.random()))]
            event_start = event_starts[rng.integers(len(event_starts))]
            belief_time = belief_times[rng.integers(len(belief_times))]
            beliefs.extend(
                tb.TimedBelief(
                    sensor=sensor,
                    source=source,
                    event_start=event_start,
                    belief_time=belief_time,
                    cumulative_probability=cp,
                    event_value=value,
                )
                for cp, value in cps
            )
        bdf = tb.BeliefsDataFrame(beliefs)
        for one_deterministic in (False, True):
            result = keep_latest_version(
                bdf, one_deterministic_belief_per_event=one_deterministic
            )
            expected = naive_keep_latest_version(
                bdf, one_deterministic_belief_per_event=one_deterministic
            )
            pd.testing.assert_frame_equal(
                pd.DataFrame(result), pd.DataFrame(expected), check_like=False
            )


def test_two_organisations_running_the_same_generator_get_their_own_source(
    db, setup_accounts
):
    """The organisation is part of what identifies a source, so an identical configuration does not put two organisations on one row."""
    from flexmeasures.data.services.data_sources import get_or_create_source

    prosumer = setup_accounts["Prosumer"]
    supplier = setup_accounts["Supplier"]
    identical = dict(
        source="Seita",
        source_type="forecaster",
        model="TrainPredictPipeline",
        version="1",
        attributes={"data_generator": {"config": {"model": "CustomLGBM"}}},
    )

    for_prosumer = get_or_create_source(**identical, account=prosumer)
    for_supplier = get_or_create_source(**identical, account=supplier)
    for_nobody = get_or_create_source(**identical)

    assert for_prosumer.id != for_supplier.id
    assert for_prosumer.account_id == prosumer.id
    assert for_supplier.account_id == supplier.id
    # Naming no organisation asks for the host's own source, rather than for whichever source happens to match otherwise.
    assert for_nobody.id not in (for_prosumer.id, for_supplier.id)
    assert for_nobody.account_id is None
    # Asking again finds the same ones back.
    assert get_or_create_source(**identical, account=prosumer).id == for_prosumer.id
    assert get_or_create_source(**identical).id == for_nobody.id


def test_a_generator_records_under_the_organisation_it_is_told_it_computes_for(
    db, app, setup_accounts, test_reporter
):
    """A data generator told which organisation it computes for records under that organisation's own source."""
    prosumer = setup_accounts["Prosumer"]
    reporter = app.data_generators["reporter"]["TestReporter"](config=dict(a="told"))

    assert reporter.source_account is None, "nothing to go by before it is told or run"
    reporter.set_source_account(prosumer)

    assert reporter.data_source.account_id == prosumer.id


def test_a_public_output_sensor_does_not_dilute_which_organisation_a_generator_records_for(
    db, app, setup_accounts, setup_generic_asset_types, test_reporter, monkeypatch
):
    """Writing to a public asset does not make a generator the host's, so it does not make the organisation ambiguous either.

    The migration fills such a source with the single organisation it wrote for, and the running code has to agree,
    or the next run would create an unowned source beside the one the migration just coupled.
    """
    prosumer = setup_accounts["Prosumer"]
    owned_asset = GenericAsset(
        name="owned site for dilution check",
        generic_asset_type=setup_generic_asset_types["battery"],
        account_id=prosumer.id,
    )
    public_asset = GenericAsset(
        name="public site for dilution check",
        generic_asset_type=setup_generic_asset_types["battery"],
    )
    db.session.add_all([owned_asset, public_asset])
    db.session.flush()
    sensors = []
    for asset in (owned_asset, public_asset):
        sensor = Sensor(
            name=f"{asset.name} output",
            generic_asset=asset,
            event_resolution=timedelta(hours=1),
        )
        db.session.add(sensor)
        sensors.append(sensor)
    db.session.flush()

    reporter_class = app.data_generators["reporter"]["TestReporter"]
    reporter = reporter_class(config=dict(a="dilution"))
    monkeypatch.setattr(
        reporter_class, "output_sensors", property(lambda self: sensors)
    )

    assert (
        reporter.source_account == prosumer
    ), "the public sensor is passed over, not counted"
    assert reporter.data_source.account_id == prosumer.id


def test_a_detached_source_is_refreshed_into_its_own_organisations_source(
    db, setup_accounts
):
    """A source that was never flushed is looked up by what it is, which includes the organisation it belongs to."""
    from flexmeasures.data.models.forecasting.utils import refresh_data_source

    prosumer = setup_accounts["Prosumer"]
    stored = DataSource(
        name="Seita",
        type="forecaster",
        model="DetachedPipeline",
        version="1",
        attributes={"data_generator": {"config": {}}},
        account=prosumer,
    )
    db.session.add(stored)
    db.session.flush()

    detached = DataSource(
        name="Seita",
        type="forecaster",
        model="DetachedPipeline",
        version="1",
        attributes={"data_generator": {"config": {}}},
        account=prosumer,
    )
    assert detached.id is None

    refreshed = refresh_data_source(detached)

    assert (
        refreshed.id == stored.id
    ), "it finds the organisation's own source, rather than making a second one"


def test_get_data_source_finds_the_source_of_the_organisation_it_is_asked_about(
    db, setup_accounts
):
    """A script's source belongs to an organisation like any other, so the lookup has to say which.

    Two organisations running the same script have a source each; without naming one,
    the lookup used to find both where it expected one, and raised rather than returning either.
    """
    from flexmeasures.data.utils import get_data_source

    prosumer, supplier = setup_accounts["Prosumer"], setup_accounts["Supplier"]
    for account in (prosumer, supplier):
        db.session.add(
            DataSource(
                name="shared script",
                type="script",
                model="Importer",
                version="1",
                account=account,
            )
        )
    db.session.flush()

    for account in (prosumer, supplier):
        found = get_data_source(
            data_source_name="shared script",
            data_source_model="Importer",
            data_source_version="1",
            account=account,
        )
        assert found.account_id == account.id

    # Naming no organisation asks for the host's own source, which is created rather than borrowed from an organisation.
    hosts_own = get_data_source(
        data_source_name="shared script",
        data_source_model="Importer",
        data_source_version="1",
    )
    assert hosts_own.account_id is None


def _aggregator_source(db, type: str, config: dict, name: str) -> DataSource:
    """A source of the given type, made by an AggregatorReporter with the given config."""
    source = DataSource(
        name,
        type=type,
        model="AggregatorReporter",
        attributes={"data_generator": {"config": config}},
    )
    db.session.add(source)
    db.session.flush()
    return source


def test_a_reporter_saving_under_the_forecaster_type_is_found_from_its_source(db, app):
    """A source of another type than its generator's own kind is looked for among the other kinds of data generator.

    A sum of forecasts is saved under a forecaster-type source (see `AggregatorReporter.source_type`), so its reporter has to be found from it.
    """
    source = _aggregator_source(
        db, "forecaster", {"method": "sum"}, "forecaster-typed aggregator"
    )

    generator = source.data_generator

    assert isinstance(generator, AggregatorReporter)
    assert generator.data_source is source


def test_a_model_registered_as_two_other_kinds_of_data_generator_is_ambiguous(
    db, app, monkeypatch
):
    """With the model registered as two kinds other than the source's own, which one made the data cannot be told, so the error names them."""
    monkeypatch.setitem(
        app.data_generators["scheduler"], "AggregatorReporter", AggregatorReporter
    )
    source = _aggregator_source(
        db, "forecaster", {"method": "sum"}, "ambiguous aggregator"
    )

    with pytest.raises(NotImplementedError, match="reporter, scheduler"):
        source.data_generator


def test_a_forecaster_typed_reporter_source_serves_reporters_only(db, app):
    """The source stores a reporter, whatever its type, so it is accepted as one and refused as a forecaster."""
    source = _aggregator_source(
        db,
        "forecaster",
        {"method": "sum"},
        "forecaster-typed aggregator for lookup",
    )

    as_reporter = get_data_generator(
        source=source,
        model="AggregatorReporter",
        config={},
        save_config=True,
        data_generator_type=Reporter,
    )
    as_forecaster = get_data_generator(
        source=source,
        model="AggregatorReporter",
        config={},
        save_config=True,
        data_generator_type=Forecaster,
    )

    assert isinstance(as_reporter, AggregatorReporter)
    assert as_reporter.data_source is source
    assert as_forecaster is None


def test_a_user_has_one_source_per_type(db, app, setup_roles_users):
    """A user's data may be recorded under a source of another type than user, such as forecaster, which is a second source of that user.

    Both keep the user's id and organisation, so either one's data stays traceable to who recorded it.
    """
    from flexmeasures.data.models.user import User
    from flexmeasures.data.services.data_sources import get_or_create_source

    user = db.session.get(User, setup_roles_users["Test Prosumer User"])

    user_source = get_or_create_source(user)
    forecaster_source = get_or_create_source(user, source_type="forecaster")

    assert user_source.type == "user"
    assert forecaster_source.type == "forecaster"
    assert forecaster_source.id != user_source.id
    for source in (user_source, forecaster_source):
        assert source.user_id == user.id
        assert source.account_id == user.account_id
        assert source.name == user.username
    # Asking again finds the same ones back.
    assert get_or_create_source(user).id == user_source.id
    assert (
        get_or_create_source(user, source_type="forecaster").id == forecaster_source.id
    )
