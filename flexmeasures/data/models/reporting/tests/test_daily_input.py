"""Reports on daily data, in a window next to a daylight saving time change (#3000)."""

from __future__ import annotations

from datetime import timedelta

import pandas as pd
import pytest

from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.reporting.aggregator import AggregatorReporter
from flexmeasures.data.models.reporting.pandas_reporter import PandasReporter
from flexmeasures.data.models.time_series import Sensor, TimedBelief


@pytest.fixture(scope="module")
def daily_sensors(db, app) -> tuple[Sensor, Sensor]:
    """A daily sensor in Europe/Amsterdam, whose value is the day of the month, and an empty one to report to.

    The clocks go forward on 29 March 2026, and back on 25 October 2026.
    """
    asset = GenericAsset(
        name="meter next to clock changes",
        generic_asset_type=GenericAssetType(name="daily meter"),
    )
    daily, report = [
        Sensor(
            name=name,
            generic_asset=asset,
            unit="kWh",
            event_resolution="P1D",
            timezone="Europe/Amsterdam",
        )
        for name in ("daily", "report")
    ]
    source = DataSource("daily meter", type="demo")
    db.session.add_all([asset, daily, report, source])
    db.session.flush()
    for first, last in (("2026-03-20", "2026-04-10"), ("2026-10-20", "2026-11-02")):
        db.session.add_all(
            TimedBelief(
                sensor=daily,
                source=source,
                event_start=day,
                belief_horizon=timedelta(0),
                event_value=float(day.day),
            )
            for day in pd.date_range(first, last, tz="Europe/Amsterdam")
        )
    db.session.flush()
    return daily, report


@pytest.mark.parametrize(
    "start, end, exp_days",
    [
        # The day after the 23-hour day, given in local time and in UTC
        ("2026-03-30T00:00+02:00", "2026-03-31T00:00+02:00", [30]),
        ("2026-03-29T22:00+00:00", "2026-03-30T22:00+00:00", [30]),
        # The week after it
        (
            "2026-03-30T00:00+02:00",
            "2026-04-06T00:00+02:00",
            [30, 31, 1, 2, 3, 4, 5],
        ),
        # From the 25th hour of the 25-hour day
        ("2026-10-25T23:30+01:00", "2026-10-27T00:00+01:00", [25, 26]),
    ],
)
@pytest.mark.parametrize("reporter_class", [AggregatorReporter, PandasReporter])
def test_report_reads_the_days_in_its_window(
    daily_sensors, reporter_class, start, end, exp_days
):
    daily, report = daily_sensors
    if reporter_class == AggregatorReporter:
        reporter, name = AggregatorReporter(), {}
    else:
        name = dict(name="days")
        reporter = PandasReporter(
            config=dict(
                required_input=[name], required_output=[name], transformations=[]
            )
        )

    results = reporter.compute(
        input=[dict(sensor=daily, **name)],
        output=[dict(sensor=report, **name)],
        start=pd.Timestamp(start),
        end=pd.Timestamp(end),
    )

    assert results[0]["data"]["event_value"].tolist() == exp_days


@pytest.mark.parametrize(
    "start, end, exp_hours",
    [
        ("2026-03-28T00:00+01:00", "2026-03-31T00:00+02:00", {28: 24, 29: 23, 30: 24}),
        ("2026-10-24T00:00+02:00", "2026-10-27T00:00+01:00", {24: 24, 25: 25, 26: 24}),
    ],
)
def test_report_converts_the_unit_of_its_output_per_day(
    db, daily_sensors, start, end, exp_hours
):
    """Energy per day is reported as average power over the 23, 24 or 25 hours of that day, also if the output marks which days are forecasts."""
    daily, report = daily_sensors
    power = Sensor(
        name=f"average power from {start}",
        generic_asset=report.generic_asset,
        unit="kW",
        event_resolution="P1D",
        timezone="Europe/Amsterdam",
    )
    db.session.add(power)
    db.session.flush()
    # The day of the clock change and the day after it are marked as forecasts
    first_forecast = sorted(exp_hours)[1]
    reporter = PandasReporter(
        config={
            "required-input": [{"name": "energy"}],
            "required-output": [
                {"name": "energy", "unit": "kWh", "source-type-from": "is-forecast"}
            ],
            "transformations": [
                {
                    "df-input": "energy",
                    "df-output": "is-forecast",
                    "method": "ge",
                    "args": [first_forecast],
                }
            ],
        }
    )

    results = reporter.compute(
        input=[dict(sensor=daily, name="energy")],
        output=[dict(sensor=power, name="energy")],
        start=pd.Timestamp(start),
        end=pd.Timestamp(end),
    )

    data = results[0]["data"]
    assert data["event_value"].tolist() == pytest.approx(
        [day / hours for day, hours in exp_hours.items()]
    )
    assert [source.type for source in data.index.get_level_values("source")] == [
        "reporter",
        "forecaster",
        "forecaster",
    ]
