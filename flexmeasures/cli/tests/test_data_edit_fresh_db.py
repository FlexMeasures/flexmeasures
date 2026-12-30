from datetime import timedelta

import pandas as pd
import pytest
from sqlalchemy import select

from flexmeasures import Sensor
from flexmeasures.cli.tests.utils import check_command_ran_without_error, to_flags
from flexmeasures.data.models.time_series import TimedBelief
from flexmeasures.tests.utils import get_test_sensor


@pytest.mark.parametrize(
    "event_starts_after, event_ends_before",
    (
        ["2021-03-28 15:00:00+00:00", "2021-03-28 16:00:00+00:00"],
        ["2021-03-28 15:10:00+00:00", "2021-03-28 15:50:00+00:00"],
    ),
)
def test_resample_sensor_data_within_window(
    app,
    fresh_db,
    setup_beliefs_fresh_db,
    event_starts_after: str,
    event_ends_before: str,
):
    from flexmeasures.cli.data_edit import resample_sensor_data

    sensor = get_test_sensor(fresh_db)
    runner = app.test_cli_runner()
    for event_resolution in (30, 60):
        cli_input = {
            "sensor": sensor.id,
            "event-resolution": event_resolution,
            "from": event_starts_after,
            "until": event_ends_before,
        }
        result = runner.invoke(
            resample_sensor_data, to_flags(cli_input) + ["--skip-integrity-check"]
        )
        check_command_ran_without_error(result)
        assert "Successfully resampled" in result.output

    event_starts = fresh_db.session.scalars(
        select(TimedBelief.event_start)
        .filter(TimedBelief.sensor_id == sensor.id)
        .distinct()
        .order_by(TimedBelief.event_start)
    ).all()
    assert event_starts == [
        pd.Timestamp("2021-03-28 15:00:00+00:00"),
        pd.Timestamp("2021-03-28 16:00:00+00:00"),
    ]


@pytest.mark.parametrize(
    "start, n_events_on_29_march",
    [
        # the window starts within 29 March
        ("2026-03-29T12:00+02:00", 23),
        # the window starts right after 29 March, which is left alone
        ("2026-03-30T00:00+02:00", 1),
    ],
)
def test_resample_daily_sensor_data_within_window(
    app,
    fresh_db,
    setup_generic_assets_fresh_db,
    setup_sources_fresh_db,
    start: str,
    n_events_on_29_march: int,
):
    """The days that occur in the window, at least in part, are split into hours and keep their total, also a day of 23 hours."""
    from flexmeasures.cli.data_edit import resample_sensor_data

    sensor = Sensor(
        name="daily sensor",
        generic_asset=setup_generic_assets_fresh_db["test_battery"],
        unit="kWh",
        event_resolution="P1D",
        timezone="Europe/Amsterdam",
        attributes={"cell-method": "sum"},
    )
    fresh_db.session.add(sensor)
    # The clocks go forward on 29 March
    days = pd.date_range("2026-03-27", "2026-03-31", freq="D", tz="Europe/Amsterdam")
    fresh_db.session.add_all(
        TimedBelief(
            sensor=sensor,
            source=setup_sources_fresh_db["Seita"],
            event_start=day,
            event_value=day.day,
            belief_horizon=timedelta(0),
        )
        for day in days
    )
    fresh_db.session.commit()

    result = app.test_cli_runner().invoke(
        resample_sensor_data,
        [
            *("--sensor", sensor.id, "--event-resolution", "PT1H"),
            *("--from", start, "--until", "2026-03-31T00:00+02:00"),
            "--skip-integrity-check",
        ],
    )
    check_command_ran_without_error(result)

    beliefs = fresh_db.session.execute(
        select(TimedBelief.event_start, TimedBelief.event_value)
        .filter(TimedBelief.sensor_id == sensor.id)
        .order_by(TimedBelief.event_start)
    ).all()
    values = pd.Series(
        [value for _, value in beliefs],
        index=pd.DatetimeIndex([start for start, _ in beliefs]).tz_convert(
            "Europe/Amsterdam"
        ),
    )
    values_per_day = values.groupby(values.index.day)
    assert values_per_day.count().to_dict() == {
        27: 1,
        28: 1,
        29: n_events_on_29_march,
        30: 24,
        31: 1,
    }
    assert values_per_day.sum().to_dict() == pytest.approx(
        {27: 27, 28: 28, 29: 29, 30: 30, 31: 31}
    )


@pytest.mark.parametrize(
    "old_resolution, new_resolution",
    [
        # Readings at the start and the end of the window are both resampled
        ("PT0M", "PT1H"),
        ("PT0M", "PT30M"),
        # The hour that starts at the end of the window is not resampled, so it is left alone
        ("PT1H", "PT0M"),
    ],
)
def test_resample_readings_within_window(
    app,
    fresh_db,
    setup_generic_assets_fresh_db,
    setup_sources_fresh_db,
    old_resolution: str,
    new_resolution: str,
):
    """Resampling hourly readings within a window, to or from a resolution of zero, keeps each of them, once."""
    from flexmeasures.cli.data_edit import resample_sensor_data

    sensor = Sensor(
        name="readings",
        generic_asset=setup_generic_assets_fresh_db["test_battery"],
        unit="kWh",
        event_resolution=old_resolution,
        timezone="Europe/Amsterdam",
        attributes={"cell-method": "point"} if new_resolution == "PT0M" else {},
    )
    fresh_db.session.add(sensor)
    start = pd.Timestamp("2026-01-01T00:00+01:00")
    fresh_db.session.add_all(
        TimedBelief(
            sensor=sensor,
            source=setup_sources_fresh_db["Seita"],
            event_start=start + timedelta(hours=hour),
            event_value=hour + 1,
            belief_time=start + timedelta(days=1),
        )
        for hour in range(4)
    )
    fresh_db.session.commit()

    result = app.test_cli_runner().invoke(
        resample_sensor_data,
        [
            *("--sensor", sensor.id, "--event-resolution", new_resolution),
            *("--from", "2026-01-01T01:00+01:00"),
            *("--until", "2026-01-01T02:00+01:00"),
            "--skip-integrity-check",
        ],
    )
    check_command_ran_without_error(result)

    beliefs = fresh_db.session.execute(
        select(TimedBelief.event_start, TimedBelief.event_value)
        .filter(TimedBelief.sensor_id == sensor.id)
        .order_by(TimedBelief.event_start)
    ).all()
    assert [((t - start) / timedelta(hours=1), value) for t, value in beliefs] == [
        (hour, hour + 1) for hour in range(4)
    ]
