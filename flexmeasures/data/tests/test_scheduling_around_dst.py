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
from flexmeasures.data.models.planning.soc_projection import (
    project_off_tick_soc_constraints,
)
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


def save_reading(db, dst_battery: dict[str, Sensor], reading: str):
    """Save a reading of 0.5 MWh on both state-of-charge sensors, without committing it."""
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


def schedule(
    dst_battery: dict[str, Sensor],
    start: pd.Timestamp,
    soc_timezone: str,
    soc_minima: list[dict] | None = None,
    relax_constraints: bool = True,
) -> pd.Series:
    """Schedule three hours, starting from the reading on the state-of-charge sensor in the given timezone."""
    return StorageScheduler(
        asset_or_sensor=dst_battery["power"],
        start=start,
        end=start + timedelta(hours=3),
        resolution=RESOLUTION,
        belief_time=start + timedelta(hours=1),
        flex_model={
            "state-of-charge": {"sensor": dst_battery[soc_timezone].id},
            "soc-min": "0 MWh",
            "soc-max": "1 MWh",
            "power-capacity": "0.4 MW",
            **({"soc-minima": soc_minima} if soc_minima else {}),
        },
        flex_context={
            "consumption-price": "100 EUR/MWh",
            "production-price": "90 EUR/MWh",
            "relax-constraints": relax_constraints,
        },
    ).compute()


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
    begin = pd.Timestamp(start).tz_convert(start_timezone)
    try:
        save_reading(db, dst_battery, reading)
        result = schedule(dst_battery, begin, "Europe/Amsterdam")
        assert len(result) == 12
        assert result.notna().all()
        # Discharging everything: this also shows that the reading was used
        assert result.sum() * 0.25 == pytest.approx(-0.5)
        pd.testing.assert_series_equal(result, schedule(dst_battery, begin, "UTC"))
    finally:
        db.session.rollback()


@pytest.mark.parametrize(
    "start, reading, next_tick",
    [
        ("2026-10-25T02:15+02:00", "2026-10-25T02:20+02:00", "2026-10-25T02:30+02:00"),
        ("2026-10-25T02:45+02:00", "2026-10-25T02:50+02:00", "2026-10-25T02:00+01:00"),
        ("2026-10-25T02:15+01:00", "2026-10-25T02:20+01:00", "2026-10-25T02:30+01:00"),
        ("2026-03-29T01:45+01:00", "2026-03-29T01:50+01:00", "2026-03-29T03:00+02:00"),
    ],
)
def test_soc_minimum_next_to_soc_reading_around_dst_change(
    db, dst_battery, start: str, reading: str, next_tick: str
):
    """A hard minimum on the tick after an off-tick reading holds, next to the bounds which that reading puts on the same tick.

    Python's datetimes in the hour that occurs twice never equal those in another timezone, so the two bounds used to replace each other.
    """
    begin = pd.Timestamp(start)
    limits = dict(
        soc_minima=[{"datetime": next_tick, "value": "0.55 MWh"}],
        relax_constraints=False,
    )
    try:
        save_reading(db, dst_battery, reading)
        result = schedule(dst_battery, begin, "Europe/Amsterdam", **limits)
        assert result.iloc[0] * 0.25 == pytest.approx(0.05)
        pd.testing.assert_series_equal(
            result,
            schedule(dst_battery, begin, "UTC", **limits),
        )
    finally:
        db.session.rollback()


@pytest.mark.parametrize(
    "target, next_tick",
    [
        ("2026-10-25T02:50+02:00", "2026-10-25T02:00+01:00"),
        ("2026-10-25T02:50+01:00", "2026-10-25T03:00+01:00"),
        ("2026-03-29T01:50+01:00", "2026-03-29T03:00+02:00"),
    ],
)
def test_off_tick_soc_target_around_dst_change(
    db, dst_battery, target: str, next_tick: str
):
    """A target in a region's timezone moves to the next tick, and a schedule that would end before that tick is extended to it."""
    target_time = pd.Timestamp(target).tz_convert("Europe/Amsterdam")
    tick = pd.Timestamp(next_tick)
    soc_targets = [
        dict(datetime=target_time, start=target_time, end=target_time, value=0.5)
    ]
    capacity = pd.Series(
        0.4, index=pd.date_range(tick - RESOLUTION, tick, freq=RESOLUTION)
    )

    projected_targets, _, _ = project_off_tick_soc_constraints(
        soc_targets=soc_targets,
        soc_maxima=None,
        soc_minima=None,
        consumption_capacity=capacity,
        production_capacity=capacity,
        resolution=RESOLUTION,
        soc_min=0,
        soc_max=1,
    )
    assert [pd.Timestamp(t["end"]) for t in projected_targets] == [tick]

    scheduler = StorageScheduler(
        asset_or_sensor=dst_battery["power"],
        start=tick - timedelta(hours=1),
        end=tick - RESOLUTION,
        resolution=RESOLUTION,
    )
    scheduler.possibly_extend_end(soc_targets)
    assert pd.Timestamp(scheduler.end) == tick
