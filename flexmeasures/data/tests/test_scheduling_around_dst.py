"""Schedules that start from a state-of-charge reading next to a daylight saving time (DST) change.

The reading comes in the timezone of its sensor. Pandas cannot floor a time in a region's timezone within the hour that occurs twice,
nor ceil one to the hour that is skipped, which used to fail the schedule.
"""

from __future__ import annotations

from datetime import timedelta

import pandas as pd
import pytest

from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.planning.storage import StorageScheduler
from flexmeasures.data.models.time_series import Sensor, TimedBelief

RESOLUTION = timedelta(minutes=15)


@pytest.fixture(scope="module")
def dst_battery(db) -> dict[str, Sensor]:
    """A power sensor, and two state-of-charge sensors that differ only in timezone."""
    battery = GenericAsset(
        name="battery scheduled around DST",
        generic_asset_type=GenericAssetType(name="battery scheduled around DST"),
    )
    sensors = {
        "power": Sensor(
            name="power",
            generic_asset=battery,
            event_resolution=RESOLUTION,
            unit="MW",
            timezone="Europe/Amsterdam",
        )
    }
    for timezone in ("Europe/Amsterdam", "UTC"):
        sensors[timezone] = Sensor(
            name=f"state of charge in {timezone}",
            generic_asset=battery,
            event_resolution=timedelta(0),
            unit="MWh",
            timezone=timezone,
        )
    db.session.add_all([battery, *sensors.values()])
    db.session.commit()
    return sensors


@pytest.mark.parametrize("start_timezone", ["Europe/Amsterdam", "UTC", "+02:00"])
@pytest.mark.parametrize(
    "start, reading",
    [
        # The night the clocks go back: 02:00-03:00 occurs twice
        ("2026-10-25T02:30+02:00", "2026-10-25T02:30+02:00"),  # on a tick
        ("2026-10-25T02:30+02:00", "2026-10-25T02:25+02:00"),  # before the start
        ("2026-10-25T02:30+02:00", "2026-10-25T02:40+02:00"),  # in the first interval
        ("2026-10-25T02:45+02:00", "2026-10-25T02:50+02:00"),  # next tick: second 02:00
        ("2026-10-25T02:00+01:00", "2026-10-25T02:05+01:00"),  # the second pass
        ("2026-10-25T02:45+01:00", "2026-10-25T02:50+01:00"),
        ("2026-10-25T03:00+01:00", "2026-10-25T02:55+01:00"),
        # The night the clocks go forward: 02:00-03:00 is skipped
        ("2026-03-29T01:45+01:00", "2026-03-29T01:50+01:00"),  # next tick: 03:00
    ],
)
def test_schedule_from_soc_reading_around_dst_change(
    db, dst_battery, start: str, reading: str, start_timezone: str
):
    """The schedule is the same as for a state-of-charge sensor in UTC."""
    source = DataSource(name="DST test source", type="demo script")
    db.session.add(source)
    for timezone in ("Europe/Amsterdam", "UTC"):
        db.session.add(
            TimedBelief(
                sensor=dst_battery[timezone],
                source=source,
                event_start=pd.Timestamp(reading).to_pydatetime(),
                belief_horizon=timedelta(0),
                event_value=0.5,
            )
        )
    db.session.flush()

    def schedule(soc_timezone: str) -> pd.Series:
        begin = pd.Timestamp(start).tz_convert(start_timezone)
        return StorageScheduler(
            asset_or_sensor=dst_battery["power"],
            start=begin,
            end=begin + timedelta(hours=3),
            resolution=RESOLUTION,
            belief_time=begin + timedelta(hours=1),
            flex_model={
                "state-of-charge": {"sensor": dst_battery[soc_timezone].id},
                "soc-min": "0 MWh",
                "soc-max": "1 MWh",
                "power-capacity": "0.4 MW",
            },
            flex_context={
                "consumption-price": "100 EUR/MWh",
                "production-price": "90 EUR/MWh",
            },
        ).compute()

    try:
        result = schedule("Europe/Amsterdam")
        assert len(result) == 12
        assert result.notna().all()
        # Discharging everything: this also shows that the reading was used
        assert result.sum() * 0.25 == pytest.approx(-0.5)
        pd.testing.assert_series_equal(result, schedule("UTC"))
    finally:
        db.session.rollback()
