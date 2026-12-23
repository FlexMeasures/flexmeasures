"""Tests of the type of source the PandasReporter saves its report under, which can follow the sources of the beliefs it read."""

from __future__ import annotations

from datetime import timedelta

import pandas as pd
import pytest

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


def _combining_config(**config) -> dict:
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
        **config,
    }


def _source_types_of(result: pd.DataFrame) -> pd.Series:
    """The type of the source of each belief, by event start."""
    return pd.Series(
        [source.type for source in result.index.get_level_values("source")],
        index=result.index.get_level_values("event_start"),
    )


def _compute(reporter: PandasReporter, price_sensors: dict, first: dict, second: dict):
    """Compute the combining report from two inputs on the price sensor, each narrowed down by its own filters."""
    return reporter.compute(
        start=START,
        end=END,
        input=[
            dict(name="first", sensor=price_sensors["price"], **first),
            dict(name="second", sensor=price_sensors["price"], **second),
        ],
        output=[dict(name="combined", sensor=price_sensors["tariff"])],
        belief_horizon=timedelta(0),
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
    reporter = PandasReporter(config=_combining_config(**{"derive-source-type": True}))
    result = _compute(
        reporter,
        price_sensors,
        dict(source_types=first),
        dict(source_types=second),
    )

    assert not result.empty
    assert set(_source_types_of(result)) == {derived_type}
    source = result.lineage.sources[0]
    assert source.model == "PandasReporter"
    assert source.attributes["data_generator"]["config"]["derive-source-type"] is True
    # the reporter's own source is still a reporter-type source, once the report is done
    assert reporter.data_source.type == "reporter"


@pytest.mark.parametrize("config", [{}, {"derive-source-type": False}])
def test_a_report_read_from_forecasts_is_saved_as_a_report_by_default(
    price_sensors, config
):
    """Without `derive-source-type` (off by default in v1.3), a report keeps its reporter-type source, whatever it read."""
    result = _compute(
        PandasReporter(config=_combining_config(**config)),
        price_sensors,
        dict(source_types=["market"]),
        dict(source_types=["forecaster"]),
    )
    assert set(_source_types_of(result)) == {"reporter"}


def test_an_input_that_read_no_forecast_has_no_say_in_the_type(price_sensors):
    """The type is judged by the sources of the beliefs read, not by the filters: an input filtering on a forecaster that has no data reads no forecast."""
    reporter = PandasReporter(config=_combining_config(**{"derive-source-type": True}))
    result = _compute(
        reporter,
        price_sensors,
        dict(source_types=["market"]),
        dict(source=price_sensors["idle_forecaster"]),
    )
    assert len(result) == 24
    assert set(_source_types_of(result)) == {"reporter"}


def test_derive_source_type_left_at_its_default_keeps_the_source(price_sensors, db):
    """Spelling out the default says nothing new, so the config dumps as though it said nothing, and keeps the source (and its hash) of the config without it."""
    without = PandasReporter(config=_combining_config())
    spelled_out = PandasReporter(
        config=_combining_config(**{"derive-source-type": False})
    )
    derived = PandasReporter(config=_combining_config(**{"derive-source-type": True}))

    stored = without.data_source.attributes["data_generator"]["config"]
    assert "derive-source-type" not in stored
    assert spelled_out.data_source.attributes["data_generator"]["config"] == stored
    assert spelled_out.data_source == without.data_source
    # turning it on is another config, with sources of its own
    assert derived.data_source != without.data_source
    assert (
        derived.data_source.attributes["data_generator"]["config"]["derive-source-type"]
        is True
    )


def test_a_reporter_set_up_from_its_forecaster_source_saves_under_the_types_its_inputs_give(
    price_sensors, db
):
    """A reporter set up again from the forecaster-type source of an earlier report saves under the types its inputs give then, not under that source's type."""
    config = _combining_config(**{"derive-source-type": True})
    forecast = _compute(
        PandasReporter(config=config),
        price_sensors,
        dict(source_types=["market"]),
        dict(source_types=["forecaster"]),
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
    )
    assert set(again.lineage.sources) == {forecaster_source}

    # from known prices only, under a reporter-type source of the same config
    report = _compute(
        reporter,
        price_sensors,
        dict(source_types=["market"]),
        dict(source_types=["market"]),
    )
    (reporter_source,) = report.lineage.sources
    assert reporter_source.type == "reporter"
    assert reporter_source.model == "PandasReporter"
    assert reporter_source.attributes_hash == forecaster_source.attributes_hash
    assert reporter.data_source is forecaster_source
