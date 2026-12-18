"""Searches with a time bound in a regional timezone, next to a daylight saving time (DST) change.

On pandas 3, such a bound has a ``zoneinfo`` timezone,
and timely-beliefs 5.0.0 shifted it by wall-clock time, so the search window was an hour off around a DST change.
These tests fail with timely-beliefs 5.0.0 and pass with 5.0.1
(see https://github.com/SeitaBV/timely-beliefs/pull/279).
"""

from __future__ import annotations

from datetime import timedelta

import pandas as pd
import pytest

from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.planning.storage import (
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
    """A quarter-hourly power sensor with values through the autumn DST change of 2026, and an SoC sensor with one reading after the spring one."""
    asset_type = GenericAssetType(name="battery by the clock")
    asset = GenericAsset(name="battery by the clock", generic_asset_type=asset_type)
    source = DataSource(name="DST test source", type="demo script")
    db.session.add_all([asset_type, asset, source])
    sensors = {
        name: Sensor(
            name=name,
            generic_asset=asset,
            event_resolution=RESOLUTION,
            unit=unit,
            timezone=TIMEZONE,
        )
        for name, unit in (("power", "kW"), ("state of charge", "kWh"))
    }
    db.session.add_all(sensors.values())
    db.session.flush()

    # In the night of 25 October 2026, the clocks go back at 01:00 UTC: local time 02:00-03:00 happens twice.
    autumn_night = pd.date_range("2026-10-25T00:00Z", "2026-10-25T04:00Z", freq="15min")
    # On 29 March 2026, the clocks go forward at 01:00 UTC; this reading is from 03:30+02:00.
    soc_reading = [pd.Timestamp("2026-03-29T01:30Z")]
    for sensor, event_starts in (
        (sensors["power"], autumn_night),
        (sensors["state of charge"], soc_reading),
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
