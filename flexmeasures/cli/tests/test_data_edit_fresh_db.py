from datetime import timedelta

import pandas as pd
import pytest
from sqlalchemy import select

from flexmeasures import Sensor
from flexmeasures.cli.tests.utils import check_command_ran_without_error, to_flags
from flexmeasures.data.models.data_sources import DataSource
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
    # Back to hours, the window must consist of whole hours
    whole_hour = ("2021-03-28 15:00:00+00:00", "2021-03-28 16:00:00+00:00")
    for event_resolution, (start, end) in (
        (30, (event_starts_after, event_ends_before)),
        (60, whole_hour),
    ):
        cli_input = {
            "sensor": sensor.id,
            "event-resolution": event_resolution,
            "from": start,
            "until": end,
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


def add_sensor(db, asset, event_resolution: str, **attributes) -> Sensor:
    sensor = Sensor(
        name=f"sensor recording per {event_resolution}",
        generic_asset=asset,
        unit="kWh",
        event_resolution=event_resolution,
        timezone="Europe/Amsterdam",
        attributes=attributes,
    )
    db.session.add(sensor)
    return sensor


def get_beliefs(db, sensor: Sensor) -> list[tuple]:
    """List the source, start, recording time and value of each belief of the sensor."""
    db.session.expire_all()
    beliefs = db.session.scalars(
        select(TimedBelief).filter(TimedBelief.sensor_id == sensor.id)
    )
    return sorted(
        (
            belief.source.version or "",
            pd.Timestamp(belief.event_start),
            pd.Timestamp(belief.belief_time),
            belief.event_value,
        )
        for belief in beliefs
    )


@pytest.mark.parametrize(
    "new_resolution, option, time, earlier, later",
    [
        (
            *("PT1H", "--from", "2026-01-01T01:20+01:00"),
            *("2026-01-01T01:00:00+01:00", "2026-01-01T02:00:00+01:00"),
        ),
        (
            *("PT1H", "--until", "2026-01-01T01:20+01:00"),
            *("2026-01-01T01:00:00+01:00", "2026-01-01T02:00:00+01:00"),
        ),
        # The times to use instead are given in the timezone of the sensor
        (
            *("PT1H", "--from", "2026-01-01T00:20Z"),
            *("2026-01-01T01:00:00+01:00", "2026-01-01T02:00:00+01:00"),
        ),
        # The second pass through the hour that occurs twice
        (
            *("PT1H", "--from", "2026-10-25T02:15+01:00"),
            *("2026-10-25T02:00:00+01:00", "2026-10-25T03:00:00+01:00"),
        ),
        # Days, months and years start with the calendar, also if the clock changes meanwhile
        (
            *("P1D", "--until", "2026-03-29T12:00+02:00"),
            *("2026-03-29T00:00:00+01:00", "2026-03-30T00:00:00+02:00"),
        ),
        (
            *("P1M", "--from", "2026-03-15T00:00+01:00"),
            *("2026-03-01T00:00:00+01:00", "2026-04-01T00:00:00+02:00"),
        ),
        (
            *("P1Y", "--until", "2026-07-01T00:00+02:00"),
            *("2026-01-01T00:00:00+01:00", "2027-01-01T00:00:00+01:00"),
        ),
    ],
)
def test_resample_refuses_window_that_cuts_through_new_event(
    app,
    fresh_db,
    setup_generic_assets_fresh_db,
    setup_sources_fresh_db,
    new_resolution: str,
    option: str,
    time: str,
    earlier: str,
    later: str,
):
    """No sensor is changed if a new event would lie only partly within the window, not even one that comes first and would be split up."""
    from flexmeasures.cli.data_edit import resample_sensor_data

    asset = setup_generic_assets_fresh_db["test_battery"]
    sensors = [add_sensor(fresh_db, asset, res) for res in ("P2Y", "PT15M")]
    start = pd.Timestamp(time).floor("h")
    fresh_db.session.add_all(
        TimedBelief(
            sensor=sensor,
            source=setup_sources_fresh_db["Seita"],
            event_start=start + i * timedelta(minutes=15),
            event_value=i,
            belief_time=start,
        )
        for sensor, n in zip(sensors, (1, 8))
        for i in range(n)
    )
    fresh_db.session.commit()
    resolutions = [sensor.event_resolution for sensor in sensors]
    beliefs = [get_beliefs(fresh_db, sensor) for sensor in sensors]

    result = app.test_cli_runner().invoke(
        resample_sensor_data,
        [
            *("--sensor", sensors[0].id, "--sensor", sensors[1].id),
            *("--event-resolution", new_resolution, option, time),
            "--skip-integrity-check",
        ],
    )

    assert result.exit_code == 1, result.output
    assert (
        f"falls within a new event. The nearest times that fit are {earlier} and {later}."
        in result.output
    )
    # The aborted command must not leave changes that a later commit would save
    fresh_db.session.commit()
    assert [get_beliefs(fresh_db, sensor) for sensor in sensors] == beliefs
    assert [sensor.event_resolution for sensor in sensors] == resolutions


@pytest.mark.parametrize(
    "resolution, new_resolution, first_event, start, end, last_event_end",
    [
        # One week and 3 days
        (
            *("P1D", "P7D", "2026-01-05T00:00+01:00"),
            *("2026-01-05T00:00+01:00", "2026-01-15T00:00+01:00"),
            "2026-01-19T00:00:00+01:00",
        ),
        # A day of 23 hours
        (
            *("PT15M", "PT2H", "2026-03-29T00:00+01:00"),
            *("2026-03-29T00:00+01:00", "2026-03-30T00:00+02:00"),
            "2026-03-30T01:00:00+02:00",
        ),
        # Nothing was recorded in the first half hour
        (
            *("PT15M", "PT1H", "2026-01-01T01:30+01:00"),
            *("2026-01-01T01:00+01:00", "2026-01-01T03:00+01:00"),
            "2026-01-01T03:30:00+01:00",
        ),
    ],
)
def test_resample_refuses_last_event_that_passes_window(
    app,
    fresh_db,
    setup_generic_assets_fresh_db,
    setup_sources_fresh_db,
    resolution: str,
    new_resolution: str,
    first_event: str,
    start: str,
    end: str,
    last_event_end: str,
):
    """Nothing changes if the last new event would run past the window, and so overlap with original data that is left alone."""
    from flexmeasures.cli.data_edit import resample_sensor_data

    sensor = add_sensor(
        fresh_db, setup_generic_assets_fresh_db["test_battery"], resolution
    )
    step = timedelta(days=1) if resolution == "P1D" else timedelta(minutes=15)
    first = pd.Timestamp(first_event)
    fresh_db.session.add_all(
        TimedBelief(
            sensor=sensor,
            source=setup_sources_fresh_db["Seita"],
            event_start=first + i * step,
            event_value=i,
            belief_time=first,
        )
        # Also record some data after the window
        for i in range((pd.Timestamp(end) - first) // step + 4)
    )
    fresh_db.session.commit()
    old_resolution, beliefs = sensor.event_resolution, get_beliefs(fresh_db, sensor)

    result = app.test_cli_runner().invoke(
        resample_sensor_data,
        [
            *("--sensor", sensor.id, "--event-resolution", new_resolution),
            *("--from", start, "--until", end, "--skip-integrity-check"),
        ],
    )

    assert result.exit_code == 1, result.output
    assert f"the last one would run until {last_event_end}" in result.output
    fresh_db.session.commit()
    assert get_beliefs(fresh_db, sensor) == beliefs
    assert sensor.event_resolution == old_resolution


def test_resample_refuses_readings_from_several_sources(
    app, fresh_db, setup_generic_assets_fresh_db, setup_sources_fresh_db
):
    """Instantaneous readings that timely-beliefs cannot resample are refused with a message that says why."""
    from flexmeasures.cli.data_edit import resample_sensor_data

    sensor = add_sensor(fresh_db, setup_generic_assets_fresh_db["test_battery"], "PT0M")
    start = pd.Timestamp("2026-01-01T00:00+01:00")
    fresh_db.session.add_all(
        TimedBelief(
            sensor=sensor,
            source=setup_sources_fresh_db[source],
            event_start=start + i * timedelta(minutes=15),
            event_value=i,
            belief_time=start,
        )
        for source in ("Seita", "ENTSO-E")
        for i in range(8)
    )
    fresh_db.session.commit()
    beliefs = get_beliefs(fresh_db, sensor)

    result = app.test_cli_runner().invoke(
        resample_sensor_data,
        ["--sensor", sensor.id, "--event-resolution", "PT1H", "--skip-integrity-check"],
    )

    assert result.exit_code == 1, result.output
    assert "does not support this for instantaneous readings" in result.output
    fresh_db.session.commit()
    assert get_beliefs(fresh_db, sensor) == beliefs


def test_resample_to_readings_until(
    app, fresh_db, setup_generic_assets_fresh_db, setup_sources_fresh_db
):
    """Resampling hourly averages to a resolution of zero gives no second value for the time at which the window ends."""
    from flexmeasures.cli.data_edit import resample_sensor_data

    sensor = add_sensor(fresh_db, setup_generic_assets_fresh_db["test_battery"], "PT1H")
    start = pd.Timestamp("2026-01-01T00:00+01:00")
    recorded_at = start + timedelta(days=1)
    fresh_db.session.add_all(
        TimedBelief(
            sensor=sensor,
            source=setup_sources_fresh_db["Seita"],
            event_start=start + timedelta(hours=hour),
            event_value=hour + 1,
            # The hour at the end of the window was recorded at another time, so another value for it could be saved, too
            belief_time=recorded_at + timedelta(days=hour // 2),
        )
        for hour in range(4)
    )
    fresh_db.session.commit()

    result = app.test_cli_runner().invoke(
        resample_sensor_data,
        [
            *("--sensor", sensor.id, "--event-resolution", "PT0M"),
            *("--until", "2026-01-01T02:00+01:00", "--skip-integrity-check"),
        ],
    )
    check_command_ran_without_error(result)

    assert [
        ((event_start - start) / timedelta(hours=1), value)
        for _, event_start, _, value in get_beliefs(fresh_db, sensor)
    ] == [(0, 1), (1, 2), (2, 3), (3, 4)]


@pytest.mark.parametrize("window", [True, False])
@pytest.mark.parametrize("case", ["meter", "correction", "two versions"])
def test_resample_sum_of_several_beliefs(
    app, fresh_db, setup_generic_assets_fresh_db, case: str, window: bool
):
    """Resampling quarters to hours keeps the total of each version of a source, and what was known at each time.

    - meter: each quarter was recorded when it ended
    - correction: one quarter was corrected later
    - two versions: two versions of a source recorded the same quarters
    """
    from flexmeasures.cli.data_edit import resample_sensor_data

    sensor = add_sensor(
        fresh_db,
        setup_generic_assets_fresh_db["test_battery"],
        "PT15M",
        **{"cell-method": "sum"},
    )
    old, new = (
        DataSource(name="Seita", type="forecaster", model="model", version=version)
        for version in ("1.0", "2.0")
    )
    start = pd.Timestamp("2026-01-01T00:00+01:00")
    quarter, hour = timedelta(minutes=15), timedelta(hours=1)
    late = start + timedelta(days=1)

    def record(source: DataSource, i: int, value: float, belief_time: pd.Timestamp):
        fresh_db.session.add(
            TimedBelief(
                sensor=sensor,
                source=source,
                event_start=start + i * quarter,
                event_value=value,
                belief_time=belief_time,
            )
        )

    # Quarters with the values 1, 2, ..., 8, so the hours add up to 10 and 26
    for i in range(8):
        record(new, i, i + 1, start + (i + 1) * quarter if case == "meter" else late)
    totals = {("2.0", 0): 10, ("2.0", 1): 26}
    if case == "correction":
        record(new, 1, 102, late + hour)
        totals["2.0", 0] = 110
    elif case == "two versions":
        for i in range(8):
            record(old, i, 100, late)
        totals.update({("1.0", 0): 400, ("1.0", 1): 400})
    fresh_db.session.commit()

    result = app.test_cli_runner().invoke(
        resample_sensor_data,
        [
            *("--sensor", sensor.id, "--event-resolution", "PT1H"),
            *(
                ("--from", start.isoformat(), "--until", (start + 2 * hour).isoformat())
                if window
                else ()
            ),
            "--skip-integrity-check",
        ],
    )
    check_command_ran_without_error(result)

    beliefs = get_beliefs(fresh_db, sensor)
    # The beliefs are sorted by recording time, so the most recent one is kept
    latest = {
        (version, (event_start - start) / hour): value
        for version, event_start, _, value in beliefs
    }
    assert latest == totals
    if case == "correction":
        assert [
            (belief_time, value)
            for _, event_start, belief_time, value in beliefs
            if event_start == start
        ] == [(late, 10), (late + hour, 110)], "The original total should be kept, too."
