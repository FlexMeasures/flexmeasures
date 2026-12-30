"""Tests of the type of source the PandasReporter saves its report under, which can follow the sources of the beliefs it read."""

from __future__ import annotations

from datetime import timedelta

import pandas as pd
import pytest
from marshmallow import ValidationError

from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.reporting.pandas_reporter import PandasReporter
from flexmeasures.data.models.time_series import Sensor, TimedBelief

START = pd.Timestamp("2026-07-01T00:00", tz="Europe/Amsterdam")
END = START + timedelta(days=2)


@pytest.fixture(scope="module")
def price_sensors(db, app):
    """A day-ahead price sensor, with known prices for the first day and forecasts and schedules for both days, and an empty tariff sensor.

    The known price of hour h is h, the forecast of hour h is 100 + h, and the schedule of hour h is 200 + h.
    """
    asset_type = GenericAssetType(name="tariff test asset type")
    asset = GenericAsset(name="tariff test asset", generic_asset_type=asset_type)
    price = Sensor(
        "day-ahead price",
        generic_asset=asset,
        event_resolution=timedelta(hours=1),
        unit="EUR/MWh",
        timezone="Europe/Amsterdam",
    )
    tariff = Sensor(
        "retail tariff",
        generic_asset=asset,
        event_resolution=timedelta(hours=1),
        unit="EUR/MWh",
        timezone="Europe/Amsterdam",
    )
    market = DataSource("day-ahead market", type="market")
    forecaster = DataSource(
        "price forecaster", type="forecaster", model="TrainPredictPipeline"
    )
    idle_forecaster = DataSource(
        "idle price forecaster", type="forecaster", model="TrainPredictPipeline"
    )
    scheduler = DataSource("price scheduler", type="scheduler")
    db.session.add_all(
        [asset_type, asset, price, tariff, market, forecaster, idle_forecaster]
    )
    db.session.add(scheduler)
    db.session.flush()

    def save(source: DataSource, hours: int, offset: float, horizon: timedelta):
        db.session.add_all(
            TimedBelief(
                sensor=price,
                source=source,
                event_start=START + timedelta(hours=hour),
                belief_horizon=horizon,
                event_value=offset + hour,
            )
            for hour in range(hours)
        )

    save(market, 24, 0, timedelta(hours=12))
    save(forecaster, 48, 100, timedelta(hours=36))
    save(scheduler, 48, 200, timedelta(hours=36))
    db.session.commit()
    return dict(
        price=price,
        tariff=tariff,
        market=market,
        forecaster=forecaster,
        idle_forecaster=idle_forecaster,
        scheduler=scheduler,
    )


def _combining_config() -> dict:
    """A config filling the gaps in one price frame with another, as a tariff fills known prices with forecasts."""
    return {
        "required-input": [{"name": "first"}, {"name": "second"}],
        "required-output": [{"name": "combined"}],
        "transformations": [
            {
                "df-input": "first",
                "df-output": "combined",
                "method": "combine_first",
                "args": ["@second"],
            },
        ],
        "droplevels": True,
    }


def _source_types_of(result: pd.DataFrame) -> pd.Series:
    """The type of the source of each belief, by event start."""
    return pd.Series(
        [source.type for source in result.index.get_level_values("source")],
        index=result.index.get_level_values("event_start"),
    )


def _compute(
    reporter: PandasReporter,
    price_sensors: dict,
    first: dict,
    second: dict,
    derive: bool | None = None,
):
    """Compute the combining report from two inputs on the price sensor, each narrowed down by its own filters.

    :param derive: The `derive-source-type` parameter, left out if None.
    """
    flag = {} if derive is None else {"derive_source_type": derive}
    return reporter.compute(
        start=START,
        end=END,
        input=[
            dict(name="first", sensor=price_sensors["price"], **first),
            dict(name="second", sensor=price_sensors["price"], **second),
        ],
        output=[dict(name="combined", sensor=price_sensors["tariff"])],
        belief_horizon=timedelta(0),
        **flag,
    )[0]["data"]


@pytest.mark.parametrize(
    "first, second, derived_type",
    [
        # known prices only (the second input is the same), so a report
        (["market"], ["market"], "reporter"),
        # any forecast read makes the whole report a forecast, though known prices take precedence for the first day
        (["market"], ["forecaster"], "forecaster"),
        # any schedule read makes it a schedule
        (["market"], ["scheduler"], "scheduler"),
        # a forecast outweighs a schedule, whichever input reads it
        (["scheduler"], ["forecaster"], "forecaster"),
        (["forecaster"], ["scheduler"], "forecaster"),
    ],
)
def test_derive_source_type_saves_a_report_under_the_type_its_inputs_give(
    price_sensors, first, second, derived_type
):
    """With `derive-source-type`, a report read from forecasts is a forecast, otherwise one read from schedules is a schedule, and otherwise it is a report."""
    reporter = PandasReporter(config=_combining_config())
    result = _compute(
        reporter,
        price_sensors,
        dict(source_types=first),
        dict(source_types=second),
        derive=True,
    )

    assert not result.empty
    assert set(_source_types_of(result)) == {derived_type}
    source = result.lineage.sources[0]
    assert source.model == "PandasReporter"
    # the reporter's own source is still a reporter-type source, once the report is done
    assert reporter.data_source.type == "reporter"


@pytest.mark.parametrize("derive", [None, False])
def test_a_report_read_from_forecasts_is_saved_as_a_report_by_default(
    price_sensors, derive
):
    """Without `derive-source-type` (off by default in v1.3), a report keeps its reporter-type source, whatever it read."""
    result = _compute(
        PandasReporter(config=_combining_config()),
        price_sensors,
        dict(source_types=["market"]),
        dict(source_types=["forecaster"]),
        derive=derive,
    )
    assert set(_source_types_of(result)) == {"reporter"}


def test_an_input_that_read_no_forecast_has_no_say_in_the_type(price_sensors):
    """The type is judged by the sources of the beliefs read, not by the filters: an input filtering on a forecaster that has no data reads no forecast."""
    reporter = PandasReporter(config=_combining_config())
    result = _compute(
        reporter,
        price_sensors,
        dict(source_types=["market"]),
        dict(source=price_sensors["idle_forecaster"]),
        derive=True,
    )
    assert len(result) == 24
    assert set(_source_types_of(result)) == {"reporter"}


def test_switching_derive_source_type_for_an_existing_report_takes_effect(
    price_sensors, db
):
    """The flag is a parameter, so switching it takes effect on a report whose source is on record already, and does not start another reporter-type source.

    Were it part of the config but left out of its hash, the source on record would be found with the flag it was first saved with.
    """
    inputs = (dict(source_types=["market"]), dict(source_types=["forecaster"]))
    source = PandasReporter(config=_combining_config()).data_source
    db.session.flush()

    sources = {}
    for derive, expected_type in [
        (None, "reporter"),
        (True, "forecaster"),
        (False, "reporter"),
    ]:
        reporter = source.data_generator
        reporter._parameters = None  # as report jobs do
        result = _compute(reporter, price_sensors, *inputs, derive=derive)
        assert set(_source_types_of(result)) == {expected_type}
        (sources[derive],) = result.lineage.sources

    assert sources[None] == sources[False] == source
    assert sources[True].attributes == source.attributes
    assert sources[True].attributes_hash == source.attributes_hash
    assert "derive-source-type" not in source.attributes["data_generator"]["config"]


def test_derive_source_type_is_refused_in_the_config():
    """The config does not take the flag, so that it can't be set where switching it would change which source a report has."""
    with pytest.raises(ValidationError, match="derive-source-type"):
        PandasReporter(config={**_combining_config(), "derive-source-type": True})


def test_a_reporter_set_up_from_its_forecaster_source_saves_under_the_types_its_inputs_give(
    price_sensors, db
):
    """A reporter set up again from the forecaster-type source of an earlier report saves under the types its inputs give then, not under that source's type."""
    forecast = _compute(
        PandasReporter(config=_combining_config()),
        price_sensors,
        dict(source_types=["market"]),
        dict(source_types=["forecaster"]),
        derive=True,
    )
    forecaster_source = forecast.lineage.sources[0]
    assert forecaster_source.type == "forecaster"
    db.session.flush()

    reporter = forecaster_source.data_generator
    assert isinstance(reporter, PandasReporter)
    assert reporter.data_source is forecaster_source

    # once again from forecasts, under the same forecaster-type source
    again = _compute(
        reporter,
        price_sensors,
        dict(source_types=["market"]),
        dict(source_types=["forecaster"]),
        derive=True,
    )
    assert set(again.lineage.sources) == {forecaster_source}

    # from known prices only, under a reporter-type source of the same config
    report = _compute(
        reporter,
        price_sensors,
        dict(source_types=["market"]),
        dict(source_types=["market"]),
        derive=True,
    )
    (reporter_source,) = report.lineage.sources
    assert reporter_source.type == "reporter"
    assert reporter_source.model == "PandasReporter"
    assert reporter_source.attributes_hash == forecaster_source.attributes_hash
    assert reporter.data_source is forecaster_source


def _tariff_config() -> dict:
    """A tariff of known prices filled with forecasts, with VAT, marking the events that have no known price as derived from forecasts.

    This is the example in the reporting docs (see `pandas_reporter_source_types`).
    """
    return {
        "required-input": [{"name": "known-price"}, {"name": "price-forecast"}],
        "required-output": [{"name": "tariff", "source-type-from": "is-forecast"}],
        "transformations": [
            {
                "df-input": "known-price",
                "df-output": "tariff",
                "method": "combine_first",
                "args": ["@price-forecast"],
            },
            {
                "df-input": "tariff",
                "df-output": "tariff",
                "method": "multiply",
                "args": [1.21],
            },
            # the known prices only cover the events that have one, so they are reindexed like the tariff first
            {
                "df-input": "known-price",
                "df-output": "is-forecast",
                "method": "reindex_like",
                "args": ["@tariff"],
            },
            {"df-input": "is-forecast", "df-output": "is-forecast", "method": "isna"},
        ],
        "droplevels": True,
    }


def _tariff_parameters(price_sensors: dict, **parameters) -> dict:
    """Read the known prices from the market, and the price forecasts from forecasters."""
    return dict(
        start=START.isoformat(),
        end=END.isoformat(),
        input=[
            {
                "name": "known-price",
                "sensor": price_sensors["price"].id,
                "source-types": ["market", "user"],
            },
            {
                "name": "price-forecast",
                "sensor": price_sensors["price"].id,
                "source-types": ["forecaster"],
            },
        ],
        output=[{"name": "tariff", "sensor": price_sensors["tariff"].id}],
        **parameters,
    )


@pytest.mark.parametrize("derive", [None, True, False])
def test_a_tariff_saves_its_events_with_a_known_price_as_a_report_and_the_others_as_a_forecast(
    price_sensors, derive
):
    """An output naming a boolean frame in `source-type-from` saves the events where it is true under a forecaster-type source, and the others under the reporter-type source.

    This needs no flag, and overrides the type the whole report would get from `derive-source-type`, which would make all of it a forecast.
    """
    flag = {} if derive is None else {"derive-source-type": derive}
    reporter = PandasReporter(config=_tariff_config())
    parameters = _tariff_parameters(price_sensors, **flag)
    result = reporter.compute(parameters=parameters)[0]["data"]

    types = _source_types_of(result)
    assert len(types) == 48
    assert (types.iloc[:24] == "reporter").all()
    assert (types.iloc[24:] == "forecaster").all()
    # known prices where there are any, and forecasts for the rest
    assert list(result["event_value"].iloc[[0, 23, 24, 47]]) == pytest.approx(
        [0, 23 * 1.21, 124 * 1.21, 147 * 1.21]
    )

    sources = {source.type: source for source in result.lineage.sources}
    assert sources["forecaster"].label.startswith("forecast by")
    assert sources["reporter"].label.startswith("report by")
    # one report, one config: the sources differ in their type only
    assert {source.model for source in sources.values()} == {"PandasReporter"}
    assert len({source.attributes_hash for source in sources.values()}) == 1
    assert reporter.data_source.type == "reporter"


def test_a_tariff_report_set_up_again_from_its_forecaster_source_saves_the_same(
    price_sensors, db
):
    """Both sources of a tariff are tied to the same reporter and config, so the report can be set up again from either, and saves under both as before."""
    from flexmeasures.data.services.reporting import compute_and_save_report

    parameters = _tariff_parameters(price_sensors)
    results, saved = compute_and_save_report(
        PandasReporter(config=_tariff_config()), parameters
    )
    db.session.commit()
    assert saved[0]["n_rows"] == 48
    sources = set(results[0]["data"].lineage.sources)
    forecaster_source = next(
        source for source in sources if source.type == "forecaster"
    )

    stored = price_sensors["tariff"].search_beliefs(
        event_starts_after=START, event_ends_before=END, most_recent_beliefs_only=False
    )
    assert set(stored.lineage.sources) == sources
    assert list(_source_types_of(stored).value_counts().sort_index().items()) == [
        ("forecaster", 24),
        ("reporter", 24),
    ]

    reporter = forecaster_source.data_generator
    assert isinstance(reporter, PandasReporter)
    again = reporter.compute(parameters=parameters)[0]["data"]
    assert set(again.lineage.sources) == sources


def test_a_tariff_report_job_saves_each_event_under_its_own_source(
    app, price_sensors, db, clean_redis
):
    """A report queued as a job, as report automations queue theirs, saves each event under the source its marker gives it."""
    from flexmeasures.data.services.reporting import run_report_job

    tariff = Sensor(
        "retail tariff, by job",
        generic_asset=price_sensors["tariff"].generic_asset,
        event_resolution=timedelta(hours=1),
        unit="EUR/MWh",
        timezone="Europe/Amsterdam",
    )
    db.session.add(tariff)
    db.session.commit()
    parameters = _tariff_parameters(price_sensors, **{"derive-source-type": True})
    parameters["output"] = [{"name": "tariff", "sensor": tariff.id}]

    reporter = PandasReporter(config=_tariff_config())
    reporter.compute(parameters=parameters, as_job=True)
    job = app.queues["reporting"].jobs[0]
    run_report_job(**job.kwargs)

    stored = tariff.search_beliefs(event_starts_after=START, event_ends_before=END)
    types = _source_types_of(stored)
    assert (types.iloc[:24] == "reporter").all()
    assert (types.iloc[24:] == "forecaster").all()


def test_add_report_saves_each_event_under_its_own_source(
    app, price_sensors, db, tmp_path
):
    """`flexmeasures add report` saves each event under the source the marker gives it, as the report automations do."""
    import json

    from flexmeasures.cli.data_add import add_report
    from flexmeasures.cli.tests.utils import check_command_ran_without_error

    tariff = Sensor(
        "retail tariff, by CLI",
        generic_asset=price_sensors["tariff"].generic_asset,
        event_resolution=timedelta(hours=1),
        unit="EUR/MWh",
        timezone="Europe/Amsterdam",
    )
    db.session.add(tariff)
    db.session.commit()
    parameters = _tariff_parameters(price_sensors)
    parameters["output"] = [{"name": "tariff", "sensor": tariff.id}]
    config_file = tmp_path / "tariff-config.json"
    config_file.write_text(json.dumps(_tariff_config()))
    parameters_file = tmp_path / "tariff-parameters.json"
    parameters_file.write_text(json.dumps(parameters))

    result = app.test_cli_runner().invoke(
        add_report,
        [
            "--reporter",
            "PandasReporter",
            "--config",
            str(config_file),
            "--parameters",
            str(parameters_file),
            "--start",
            START.isoformat(),
            "--end",
            END.isoformat(),
        ],
    )
    check_command_ran_without_error(result)

    stored = tariff.search_beliefs(event_starts_after=START, event_ends_before=END)
    types = _source_types_of(stored)
    assert len(types) == 48
    assert (types.iloc[:24] == "reporter").all()
    assert (types.iloc[24:] == "forecaster").all()


def test_a_marker_has_to_say_something_about_every_event(price_sensors):
    """A marker that leaves out events of its output is refused, as such an event could be taken for one derived from firm data only."""
    config = _tariff_config()
    # leave out the reindexing, so the marker only covers the events with a known price
    config["transformations"] = [
        step for step in config["transformations"] if step["method"] != "reindex_like"
    ]
    config["transformations"][-1]["df-input"] = "known-price"
    reporter = PandasReporter(config=config)
    with pytest.raises(ValueError, match="says nothing about 24 of its 48 events"):
        reporter.compute(parameters=_tariff_parameters(price_sensors))


@pytest.mark.parametrize("as_job", [False, True])
def test_a_marker_cannot_be_combined_with_a_belief_horizon(
    app, price_sensors, clean_redis, as_job
):
    """A belief horizon would date a forecast and the report that later replaces it the same, so it is refused, also before queueing a job."""
    reporter = PandasReporter(config=_tariff_config())
    parameters = _tariff_parameters(price_sensors, **{"belief-horizon": "PT0H"})
    with pytest.raises(ValueError, match="cannot be combined with a `belief-horizon`"):
        reporter.compute(parameters=parameters, as_job=as_job)
    assert app.queues["reporting"].count == 0


def test_an_output_without_a_marker_can_have_a_belief_horizon(price_sensors):
    """A belief horizon is only refused for outputs that tell forecasts apart per event."""
    config = _tariff_config()
    config["required-output"] = [{"name": "tariff"}]
    parameters = _tariff_parameters(price_sensors, **{"belief-horizon": "PT0H"})
    result = PandasReporter(config=config).compute(parameters=parameters)[0]["data"]
    assert (result.belief_horizons == timedelta(0)).all()


def test_a_marker_has_to_hold_booleans(price_sensors):
    """A marker that holds prices rather than booleans is refused."""
    config = _tariff_config()
    config["required-output"] = [{"name": "tariff", "source-type-from": "tariff"}]
    reporter = PandasReporter(config=config)
    with pytest.raises(ValueError, match="does not hold booleans"):
        reporter.compute(parameters=_tariff_parameters(price_sensors))


def test_a_marker_has_to_be_computed(app):
    """A marker naming a frame the transformations do not compute is refused with the config."""
    from marshmallow import ValidationError

    config = _tariff_config()
    config["required-output"] = [{"name": "tariff", "source-type-from": "is_firm"}]
    with pytest.raises(ValidationError, match="Cannot find `is_firm`"):
        PandasReporter(config=config)
