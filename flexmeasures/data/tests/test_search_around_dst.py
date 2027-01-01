"""Searches with a time bound in a regional timezone, next to a daylight saving time (DST) change.

On pandas 3, such a bound has a ``zoneinfo`` timezone,
and timely-beliefs 5.0.0 shifted it by wall-clock time, so the search window was an hour off around a DST change.
The tests that search directly fail with timely-beliefs 5.0.0 and pass with 5.0.1
(see https://github.com/SeitaBV/timely-beliefs/pull/279).

A scheduler shifts its start before it searches,
so the tests with a scheduler cover that it does not do so by wall-clock time, either.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
import pytz

from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.planning import Scheduler
from flexmeasures.data.models.planning.storage import (
    StorageScheduler,
    nearest_soc_belief,
    soc_lookup_radius,
)
from flexmeasures.data.models.time_series import Sensor, TimedBelief

TIMEZONE = "Europe/Amsterdam"
RESOLUTION = timedelta(minutes=15)


def regional(time: str) -> pd.Timestamp:
    """A time in the regional timezone, as a plugin or a script may pass it to a search."""
    return pd.Timestamp(time).tz_convert(TIMEZONE)


@pytest.fixture(scope="module")
def setup_dst_sensors(db) -> dict[str, Sensor]:
    """A quarter-hourly power sensor with values through the autumn DST change of 2026, and two SoC sensors with one reading each after the spring one."""
    asset_type = GenericAssetType(name="battery")
    asset = GenericAsset(name="battery by the clock", generic_asset_type=asset_type)
    source = DataSource(name="DST test source", type="demo script")
    db.session.add_all([asset_type, asset, source])
    sensors = {
        name: Sensor(
            name=name,
            generic_asset=asset,
            event_resolution=resolution,
            unit=unit,
            timezone=TIMEZONE,
        )
        for name, unit, resolution in (
            ("power", "kW", RESOLUTION),
            ("state of charge", "kWh", RESOLUTION),
            ("earlier state of charge", "kWh", timedelta(0)),
        )
    }
    db.session.add_all(sensors.values())
    db.session.flush()

    # In the night of 25 October 2026, the clocks go back at 01:00 UTC: local time 02:00-03:00 happens twice.
    autumn_night = pd.date_range("2026-10-25T00:00Z", "2026-10-25T04:00Z", freq="15min")
    # On 29 March 2026, the clocks go forward at 01:00 UTC; these readings are from 03:30+02:00 and 03:15+02:00.
    soc_reading = [pd.Timestamp("2026-03-29T01:30Z")]
    earlier_soc_reading = [pd.Timestamp("2026-03-29T01:15Z")]
    for sensor, event_starts in (
        (sensors["power"], autumn_night),
        (sensors["state of charge"], soc_reading),
        (sensors["earlier state of charge"], earlier_soc_reading),
    ):
        db.session.add_all(
            TimedBelief(
                sensor=sensor,
                source=source,
                event_start=event_start.to_pydatetime(),
                belief_horizon=timedelta(0),
                event_value=1.0,
            )
            for event_start in event_starts
        )
    db.session.commit()
    return sensors


def test_soc_lookup_with_regional_start_after_spring_dst_change(setup_dst_sensors):
    """A schedule starting at 04:00 on the day the clocks went forward finds the state-of-charge reading of 03:30."""
    sensor = setup_dst_sensors["state of charge"]
    start = regional("2026-03-29T04:00+02:00")

    reading = nearest_soc_belief(sensor, start, soc_lookup_radius(RESOLUTION))

    assert reading is not None
    assert reading["event_start"] == pd.Timestamp("2026-03-29T01:30Z")


def test_search_with_regional_bounds_in_repeated_hour_of_autumn_dst_change(
    setup_dst_sensors,
):
    """A window from the second 02:30 of the night the clocks go back returns the events in that window, and no earlier ones."""
    sensor = setup_dst_sensors["power"]
    after = regional("2026-10-25T02:30+01:00")
    before = regional("2026-10-25T04:00+01:00")

    bdf = sensor.search_beliefs(
        events_occurring_after=after, events_occurring_before=before
    )

    expected = pd.date_range(after, before, freq=RESOLUTION, inclusive="left")
    assert len(expected) == 6
    assert sorted(bdf.event_starts) == list(expected.tz_convert("UTC"))


def test_scheduler_with_zoneinfo_start_finds_soc_reading_after_spring_dst_change(
    setup_dst_sensors,
):
    """A scheduler started with a plain zoneinfo datetime, at 03:30 on the day the clocks went forward, finds the reading of 03:15.

    On the wall clock, an hour before this start is a time that was skipped that night, which Python takes to be the start itself.
    Searching from there would miss every reading before the start.
    """
    start = datetime(2026, 3, 29, 3, 30, tzinfo=ZoneInfo(TIMEZONE))
    scheduler = StorageScheduler(
        asset_or_sensor=setup_dst_sensors["power"],
        start=start,
        end=start + timedelta(hours=6),
        resolution=RESOLUTION,
        flex_model={
            "state-of-charge": {
                "sensor": setup_dst_sensors["earlier state of charge"].id
            },
            "soc-min": "0 kWh",
            "soc-max": "5 kWh",
            "power-capacity": "2 kW",
        },
    )

    scheduler.deserialize_config()

    assert scheduler.flex_model["soc_at_start"] == pytest.approx(0.001)  # MWh


def test_scheduler_accepts_zoneinfo_period_within_repeated_hour(setup_dst_sensors):
    """A period from the first 02:45 to the second 02:15 in the night the clocks go back lasts half an hour, although the wall clock runs backwards."""
    start = datetime(2026, 10, 25, 2, 45, tzinfo=ZoneInfo(TIMEZONE))
    end = datetime(2026, 10, 25, 2, 15, tzinfo=ZoneInfo(TIMEZONE), fold=1)
    scheduler = Scheduler(
        asset_or_sensor=setup_dst_sensors["power"],
        start=start,
        end=end,
        belief_time=end,
    )

    scheduler.deserialize_timing_config()  # raises an error if the start is after the end

    assert scheduler.end - scheduler.start == timedelta(minutes=30)
    # Both times in the repeated hour keep their instant, and so does the belief time
    assert scheduler.start == pd.Timestamp("2026-10-25T00:45Z")
    assert scheduler.end == pd.Timestamp("2026-10-25T01:15Z")
    assert scheduler.belief_time == pd.Timestamp("2026-10-25T01:15Z")


@pytest.mark.parametrize(
    "start",
    [
        regional("2026-03-29T03:30+02:00"),
        pytz.timezone(TIMEZONE).localize(datetime(2026, 3, 29, 3, 30)),
        datetime(2026, 3, 29, 1, 30, tzinfo=timezone.utc),
        datetime.fromisoformat("2026-03-29T03:30+02:00"),
    ],
    ids=["pd.Timestamp", "pytz", "UTC", "fixed offset"],
)
def test_scheduler_leaves_other_times_alone(setup_dst_sensors, start):
    """Times that already move by actual time are kept as they were passed, in type and value."""
    end = start + timedelta(hours=6)
    scheduler = Scheduler(
        asset_or_sensor=setup_dst_sensors["power"],
        start=start,
        end=end,
        belief_time=start,
    )

    assert scheduler.start is start
    assert scheduler.end is end
    assert scheduler.belief_time is start
