from __future__ import annotations

from datetime import datetime, timedelta, timezone
import time
from zoneinfo import ZoneInfo

from dateutil import tz
from isodate import duration_isoformat as original_duration_isoformat
import pandas as pd
from pandas.tseries.frequencies import to_offset
import pytz
import pytest
from timely_beliefs import NominalDuration

from flexmeasures.utils.time_utils import (
    as_utc_isoformat,
    ceil_to_resolution,
    duration_isoformat,
    ensure_absolute_arithmetic,
    exact_duration_str,
    determine_minimum_resampling_resolution,
    floor_to_event_start,
    localized_datetime_str,
    floor_to_resolution,
    get_first_day_of_next_month,
    server_now,
    naturalized_datetime_str,
    get_most_recent_clocktime_window,
    apply_offset_chain,
    parse_offset,
    to_calendar_offset,
    to_utc_timestamp,
)


@pytest.mark.parametrize(
    "td, iso",
    [
        (timedelta(hours=1), "PT1H"),
        (timedelta(hours=14), "PT14H"),
        (timedelta(hours=24), "PT24H"),
        (timedelta(days=1), "PT24H"),
        (timedelta(days=1, seconds=22), "PT24H22S"),
        (timedelta(days=1, seconds=122), "PT24H2M2S"),
    ],
)
def test_duration_isoformat(td: timedelta, iso: str):
    assert duration_isoformat(td) == iso


@pytest.mark.parametrize(
    "td, iso",
    [
        (timedelta(hours=1), "PT1H"),
        (timedelta(hours=14), "PT14H"),
        # todo: if the following test cases fail, we can start using isodate.duration_isoformat again (see #459)
        (timedelta(hours=24), "P1D"),
        (timedelta(days=1), "P1D"),
        (timedelta(days=1, seconds=22), "P1DT22S"),
        (timedelta(days=1, seconds=122), "P1DT2M2S"),
    ],
)
def test_original_duration_isoformat(td: timedelta, iso: str):
    assert original_duration_isoformat(td) == iso


@pytest.mark.parametrize(
    "dt, expected",
    [
        (None, None),
        (
            datetime(2026, 6, 12, 10, 30),
            "2026-06-12T10:30:00+00:00",
        ),
        (
            datetime(2026, 6, 12, 12, 30, tzinfo=timezone.utc),
            "2026-06-12T12:30:00+00:00",
        ),
        (
            pytz.timezone("Europe/Amsterdam").localize(datetime(2026, 6, 12, 14, 30)),
            "2026-06-12T12:30:00+00:00",
        ),
    ],
)
def test_as_utc_isoformat(dt, expected):
    assert as_utc_isoformat(dt) == expected


@pytest.mark.parametrize(
    "dt_tz, now, server_tz, delta_in_h, exp_result",
    # there can be two results depending of today's date, due to humanize.
    # Monekypatching was too hard.
    [
        (None, pd.Timestamp.now("UTC"), "UTC", 3, "3 hours ago"),
        (
            None,
            pd.Timestamp.now("UTC").tz_convert("Asia/Seoul"),
            "UTC",
            3,
            "3 hours ago",
        ),
        (None, datetime.now(timezone.utc), "UTC", 3, "3 hours ago"),
        (
            None,
            datetime.now(timezone.utc).replace(tzinfo=None),
            "UTC",
            3,
            "3 hours ago",
        ),
        (
            None,
            datetime(2021, 5, 17, 3),
            "Europe/Amsterdam",
            48,
            ("May 15", "May 15 2021"),
        ),
        ("Asia/Seoul", "server_now", "Europe/Amsterdam", 1, "an hour ago"),
        (
            "UTC",
            datetime(2021, 5, 17, 3),
            "Asia/Seoul",
            24 * 7,
            ("May 10", "May 10 2021"),
        ),
        ("UTC", datetime(2021, 5, 17, 3), "Asia/Seoul", None, "never"),
    ],
)
def test_naturalized_datetime_str(
    app,
    monkeypatch,
    dt_tz,
    now,
    server_tz,
    delta_in_h,
    exp_result,
):
    monkeypatch.setitem(app.config, "FLEXMEASURES_TIMEZONE", server_tz)
    if now == "server_now":
        now = server_now()  # done this way as it needs (patched) app context
    if now.tzinfo is None:
        now = now.replace(tzinfo=pytz.utc)  # assuming UTC
    if delta_in_h is not None:
        h_ago = now - timedelta(hours=delta_in_h)
        if dt_tz is not None:
            h_ago = h_ago.astimezone(pytz.timezone(dt_tz))
    else:
        h_ago = None
    if isinstance(exp_result, tuple):
        assert naturalized_datetime_str(h_ago, now=now) in exp_result
    else:
        assert naturalized_datetime_str(h_ago, now=now) == exp_result


@pytest.mark.parametrize(
    "window_size, now, exp_start, exp_end, grace_period",
    [
        (
            5,
            datetime(2021, 4, 30, 15, 1),
            datetime(2021, 4, 30, 14, 55),
            datetime(2021, 4, 30, 15),
            0,
        ),
        (
            15,
            datetime(2021, 4, 30, 3, 36),
            datetime(2021, 4, 30, 3, 15),
            datetime(2021, 4, 30, 3, 30),
            0,
        ),
        (
            5,
            datetime(2021, 4, 30, 9, 15, 16),
            datetime(2021, 4, 30, 9, 10),
            datetime(2021, 4, 30, 9, 15),
            0,
        ),
        (
            10,
            datetime(2021, 4, 30, 0, 5),
            datetime(2021, 4, 29, 23, 50),
            datetime(2021, 4, 30, 0, 0),
            0,
        ),
        (
            5,
            datetime(
                2021, 5, 20, 10, 5, 34
            ),  # less than grace period into the new window
            datetime(2021, 5, 20, 9, 55),
            datetime(2021, 5, 20, 10, 0),
            60,
        ),
        (
            5,
            datetime(2021, 5, 20, 10, 7, 4),
            datetime(2021, 5, 20, 9, 55),
            datetime(2021, 5, 20, 10, 0),
            130,  # grace period > 2 minutes
        ),
        (
            60,
            datetime(2021, 1, 1, 0, 4),  # new year
            datetime(2020, 12, 31, 23, 00),
            datetime(2021, 1, 1, 0, 0),
            0,
        ),
        (
            60,
            datetime(2021, 3, 28, 3, 10),  # DST transition
            datetime(2021, 3, 28, 2),
            datetime(2021, 3, 28, 3),
            0,
        ),
    ],
)
def test_recent_clocktime_window(window_size, now, exp_start, exp_end, grace_period):
    start, end = get_most_recent_clocktime_window(
        window_size, now=now, grace_period_in_seconds=grace_period
    )
    assert start == exp_start
    assert end == exp_end


def test_recent_clocktime_window_invalid_window():
    with pytest.raises(AssertionError):
        get_most_recent_clocktime_window(25, now=datetime(2021, 4, 30, 3, 36))
        get_most_recent_clocktime_window(120, now=datetime(2021, 4, 30, 3, 36))
        get_most_recent_clocktime_window(0, now=datetime(2021, 4, 30, 3, 36))


@pytest.mark.parametrize(
    "input_date, offset_chain, output_date",
    [
        (datetime(2023, 5, 17, 10, 15), ",,, , , ", datetime(2023, 5, 17, 10, 15)),
        (datetime(2023, 5, 17, 10, 15), "", datetime(2023, 5, 17, 10, 15)),
        (datetime(2023, 5, 17, 10, 15), ",,hb, , , ", datetime(2023, 5, 17, 10)),
        (datetime(2023, 5, 17, 10, 15), "DB", datetime(2023, 5, 17)),
        (datetime(2023, 5, 17, 10, 15), "2D,DB", datetime(2023, 5, 19)),
        (datetime(2023, 5, 17, 10, 15), "-2D,DB", datetime(2023, 5, 15)),
        # The day of this moment started on May 17th in Amsterdam (but started on May 16th in UTC).
        (
            pytz.timezone("Europe/Amsterdam").localize(datetime(2023, 5, 17, 0, 15)),
            "DB",
            pytz.timezone("Europe/Amsterdam").localize(datetime(2023, 5, 17)),
        ),
        # Check Pandas structure, too.
        (
            pd.Timestamp("2023-05-17T00:15", tz="Europe/Amsterdam"),
            "DB",
            pd.Timestamp("2023-05-17", tz="Europe/Amsterdam"),
        ),
        # Days are calendar days across DST transitions (in 2026, clocks go back on October 25th and forward on March 29th in Amsterdam).
        (
            pd.Timestamp("2026-10-24T00:12", tz="Europe/Amsterdam"),
            "2D,DB",
            pd.Timestamp("2026-10-26", tz="Europe/Amsterdam"),
        ),
        (
            pd.Timestamp("2026-10-24T12:00", tz="Europe/Amsterdam"),
            "1D",
            pd.Timestamp("2026-10-25T12:00", tz="Europe/Amsterdam"),
        ),
        (
            pd.Timestamp("2026-03-28T23:30", tz="Europe/Amsterdam"),
            "1D,DB",
            pd.Timestamp("2026-03-29", tz="Europe/Amsterdam"),
        ),
        # Where the same wall-clock time a day later does not exist or occurs twice, a day is exactly 24 hours.
        (
            pd.Timestamp("2026-03-28T02:30", tz="Europe/Amsterdam"),
            "1D",
            pd.Timestamp("2026-03-29T03:30", tz="Europe/Amsterdam"),
        ),
        (
            pd.Timestamp("2026-03-30T02:30", tz="Europe/Amsterdam"),
            "-1D",
            pd.Timestamp("2026-03-29T01:30", tz="Europe/Amsterdam"),
        ),
        (
            pd.Timestamp("2026-10-26T02:30", tz="Europe/Amsterdam"),
            "-1D",
            pd.Timestamp("2026-10-25T01:30", tz="UTC"),
        ),
        (
            pd.Timestamp("2026-10-24T02:30", tz="Europe/Amsterdam"),
            "1D",
            pd.Timestamp("2026-10-25T00:30", tz="UTC"),
        ),
        # The hour begins on both occurrences of the repeated hour.
        (
            pd.Timestamp("2026-10-25T00:40", tz="UTC").tz_convert("Europe/Amsterdam"),
            "HB",
            pd.Timestamp("2026-10-25T00:00", tz="UTC"),
        ),
        (
            pd.Timestamp("2026-10-25T01:40", tz="UTC").tz_convert("Europe/Amsterdam"),
            "HB",
            pd.Timestamp("2026-10-25T01:00", tz="UTC"),
        ),
        # Offsets spelled as before pandas 3, which pandas 3 refuses, keep their meaning.
        (
            pd.Timestamp("2026-12-14T23:03", tz="Europe/Amsterdam"),
            "HB,-3H",
            pd.Timestamp("2026-12-14T20:00", tz="Europe/Amsterdam"),
        ),
        (
            pd.Timestamp("2026-12-14T23:03", tz="Europe/Amsterdam"),
            "-15T,-30S",
            pd.Timestamp("2026-12-14T22:47:30", tz="Europe/Amsterdam"),
        ),
        (
            pd.Timestamp("2026-11-14T12:00", tz="Europe/Amsterdam"),
            "1M,DB",
            pd.Timestamp("2026-11-30", tz="Europe/Amsterdam"),
        ),
        (
            pd.Timestamp("2026-02-14T12:00", tz="Europe/Amsterdam"),
            "-1Q-JAN,DB",
            pd.Timestamp("2026-01-31", tz="Europe/Amsterdam"),
        ),
        (
            pd.Timestamp("2026-02-14T12:00", tz="Europe/Amsterdam"),
            "1A,DB",
            pd.Timestamp("2026-12-31", tz="Europe/Amsterdam"),
        ),
        # In Santiago, clocks go forward at midnight, so that day begins at 01:00.
        (
            pd.Timestamp("2026-09-06T12:00", tz="America/Santiago"),
            "DB",
            pd.Timestamp("2026-09-06T01:00", tz="America/Santiago"),
        ),
    ],
)
def test_apply_offset_chain(
    input_date: pd.Timestamp | datetime,
    offset_chain: str,
    output_date: pd.Timestamp | datetime,
):
    assert apply_offset_chain(input_date, offset_chain) == output_date


@pytest.mark.parametrize(
    "old_spelling, new_spelling",
    [
        ("1H30T", "1h30min"),
        ("-1.5H", "-1.5h"),
        ("-1Q-jan", "-1QE-JAN"),
        ("W-mon", "W-MON"),
        ("CBM", "CBME"),
        # The "N" here is an option of the offset, not the nanosecond alias.
        ("RE-N-DEC-MON", "RE-N-DEC-MON"),
    ],
)
def test_parse_offset_reads_other_spellings_from_before_pandas_3(
    old_spelling: str, new_spelling: str
):
    """Pandas 2 also read the renamed aliases in compounds and fractions, anchors in lowercase, and "CBM"."""
    assert parse_offset(old_spelling) == to_offset(new_spelling)


@pytest.mark.parametrize("offset_chain", ["HB,-3X", "-PT3H", "1D,day"])
def test_apply_offset_chain_refuses_what_it_cannot_apply(offset_chain: str):
    """An offset that is none of the ones it knows is refused, rather than skipped, which would silently move the result."""
    with pytest.raises(ValueError, match="is not a valid Pandas offset string"):
        apply_offset_chain(
            pd.Timestamp("2026-12-14T23:03", tz="Europe/Amsterdam"), offset_chain
        )


@pytest.mark.parametrize(
    "input_value, expected_output",
    [
        (datetime(2024, 4, 28, 8, 55, 58), 1714294558.0),
        (pd.Timestamp("2024-04-28 08:55:58", tz="UTC").to_pydatetime(), 1714294558.0),
        ("Sun, 28 Apr 2024 08:55:58 GMT", 1714294558.0),
        ("Invalid date string", None),
        (None, None),
    ],
)
def test_to_utc_timestamp(input_value, expected_output):
    result = to_utc_timestamp(input_value)
    if expected_output is None:
        assert result is None
    else:
        assert result == pytest.approx(expected_output)


@pytest.mark.parametrize(
    "duration, expected",
    [
        (timedelta(hours=6), "6 hours"),
        (timedelta(hours=1), "1 hour"),
        (timedelta(minutes=90), "90 minutes"),
        (timedelta(minutes=1), "1 minute"),
        (timedelta(days=1), "24 hours"),
    ],
)
def test_exact_duration_str(duration: timedelta, expected: str):
    assert exact_duration_str(duration) == expected


def test_with_epoch_milliseconds_writes_the_json_that_pandas_2_wrote():
    """Datetimes and timedeltas become milliseconds (truncated toward zero), missing values become null, and pandas does not warn."""
    import json
    import warnings

    from flexmeasures.utils.time_utils import with_epoch_milliseconds

    df = pd.DataFrame(
        {
            "start": pd.to_datetime(
                ["2026-10-25 02:30+02:00", None, "2026-01-01 00:00:00.123456+01:00"],
                utc=True,
                format="ISO8601",
            ).tz_convert("Europe/Amsterdam"),
            "naive": pd.to_datetime(["2026-01-01", "2026-01-02", None]),
            "horizon": pd.to_timedelta(["1h", None, "-1500us"]),
            "value": [1.5, None, 3.0],
        }
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        records = json.loads(with_epoch_milliseconds(df).to_json(orient="records"))
    assert records == [
        {
            "start": 1792888200000,
            "naive": 1767225600000,
            "horizon": 3600000,
            "value": 1.5,
        },
        {"start": None, "naive": 1767312000000, "horizon": None, "value": None},
        {"start": 1767222000123, "naive": None, "horizon": -1, "value": 3.0},
    ]


@pytest.mark.parametrize(
    "resolution, offset",
    [
        # Only calendar units step through the calendar
        (NominalDuration(days=1), pd.offsets.Day(1)),
        (NominalDuration(days=7), pd.offsets.Day(7)),
        ("1D", pd.offsets.Day(1)),
        # A timedelta is a fixed amount of time, also if it is as long as most days
        (timedelta(days=1), pd.offsets.Hour(24)),
        (timedelta(days=7), pd.offsets.Hour(168)),
        ("24h", pd.offsets.Hour(24)),
        # Other resolutions keep a fixed duration
        (timedelta(minutes=15), pd.offsets.Minute(15)),
        (timedelta(hours=25), pd.offsets.Hour(25)),
        ("15min", pd.offsets.Minute(15)),
        # Offsets pass through
        (pd.offsets.Day(1), pd.offsets.Day(1)),
        (pd.offsets.MonthBegin(1), pd.offsets.MonthBegin(1)),
    ],
)
def test_to_calendar_offset(resolution, offset):
    assert to_calendar_offset(resolution) == offset


def test_to_calendar_offset_steps_by_local_midnights_across_dst():
    """Daily steps land on local midnights after DST ends, as they did on pandas 2."""
    index = pd.date_range(
        "2025-10-25",
        periods=4,
        freq=to_calendar_offset(NominalDuration(days=1)),
        tz="Europe/Amsterdam",
    )
    assert all(t.hour == 0 for t in index)

    fixed_steps = pd.date_range(
        "2025-10-25",
        periods=4,
        freq=to_calendar_offset(timedelta(days=1)),
        tz="Europe/Amsterdam",
    )
    assert [t.hour for t in fixed_steps] == [0, 0, 23, 23]


@pytest.mark.parametrize(
    "resolution, expected",
    [
        ("P1D", "2026-08-05"),
        ("P7D", "2026-08-05"),
        ("P1M", "2026-08-01"),
        ("P3M", "2026-07-01"),
        ("P1Y", "2026-01-01"),
        # counting five-month periods from new year would start over each year
        ("P5M", "2026-08-01"),
    ],
)
def test_floor_to_event_start_on_the_calendar_of_the_sensor(resolution, expected):
    """The start of the day is that of the sensor's timezone, rather than of the UTC offset that came with the datetime."""
    floored = floor_to_event_start(
        pd.Timestamp("2026-08-04T22:30+00:00"),
        NominalDuration.from_isoformat(resolution),
        "Europe/Amsterdam",
    )
    assert floored == pd.Timestamp(expected, tz="Europe/Amsterdam")


def test_to_calendar_offset_steps_by_months():
    index = pd.date_range(
        "2026-01-01", periods=3, freq=to_calendar_offset(NominalDuration(months=1))
    )
    assert [str(t.date()) for t in index] == ["2026-01-01", "2026-02-01", "2026-03-01"]


def test_minimum_resolution_out_of_a_day_and_24_hours():
    """Which of these is shorter depends on the day, so asking for the shortest should not fail."""
    day, hours = NominalDuration(days=1), timedelta(hours=24)
    assert determine_minimum_resampling_resolution([day, hours]) == day
    assert (
        determine_minimum_resampling_resolution(
            [NominalDuration(months=1), day, timedelta(0)]
        )
        == day
    )


def test_duration_isoformat_tells_a_day_from_24_hours():
    assert duration_isoformat(NominalDuration(days=1)) == "P1D"
    assert duration_isoformat(timedelta(days=1)) == "PT24H"


@pytest.mark.parametrize("system_timezone", ["UTC", "Europe/Amsterdam", "Asia/Seoul"])
@pytest.mark.parametrize("tzinfo", [None, timezone.utc])
def test_localized_datetime_str_ignores_the_system_timezone(
    app, monkeypatch, system_timezone, tzinfo
):
    """Pages show times in FLEXMEASURES_TIMEZONE, whatever the timezone of the operating system."""
    monkeypatch.setitem(app.config, "FLEXMEASURES_TIMEZONE", "Europe/Amsterdam")
    monkeypatch.setenv("TZ", system_timezone)
    time.tzset()
    try:
        shown = localized_datetime_str(datetime(2026, 12, 26, 14, 0, tzinfo=tzinfo))
    finally:
        monkeypatch.undo()
        time.tzset()
    assert shown == "2026-12-26 03:00 PM"


def test_first_day_of_next_month_ignores_the_system_timezone(monkeypatch):
    """Two servers agree on the next month, also when it is a month later already in the timezone of one of their operating systems."""
    months = []
    try:
        # These two are 26 hours apart, so a server in one of them is always a day ahead, and now and then a month
        for system_timezone in ("Etc/GMT+12", "Etc/GMT-14"):
            monkeypatch.setenv("TZ", system_timezone)
            time.tzset()
            months.append(get_first_day_of_next_month())
    finally:
        monkeypatch.undo()
        time.tzset()
    assert months[0].tzinfo == months[1].tzinfo == timezone.utc
    assert timedelta(0) <= months[1] - months[0] < timedelta(minutes=1)


@pytest.mark.parametrize(
    "tz, dt, resolution, floored, ceiled",
    [
        # Both passes through the hour that occurs twice, when the clocks go back
        (
            "Europe/Amsterdam",
            "2026-10-25T02:50+02:00",
            timedelta(minutes=15),
            "2026-10-25T02:45+02:00",
            "2026-10-25T02:00+01:00",
        ),
        (
            "Europe/Amsterdam",
            "2026-10-25T02:50+01:00",
            timedelta(minutes=15),
            "2026-10-25T02:45+01:00",
            "2026-10-25T03:00+01:00",
        ),
        # On a tick already
        (
            "Europe/Amsterdam",
            "2026-10-25T02:45+02:00",
            timedelta(minutes=15),
            "2026-10-25T02:45+02:00",
            "2026-10-25T02:45+02:00",
        ),
        # Just before the hour that is skipped, when the clocks go forward
        (
            "Europe/Amsterdam",
            "2026-03-29T01:50+01:00",
            timedelta(minutes=15),
            "2026-03-29T01:45+01:00",
            "2026-03-29T03:00+02:00",
        ),
        # Hours start on the local hour, also where the UTC offset is not in whole hours
        (
            "Asia/Kolkata",
            "2026-10-25T02:50+05:30",
            timedelta(hours=1),
            "2026-10-25T02:00+05:30",
            "2026-10-25T03:00+05:30",
        ),
        # Days start at local midnight, also if they last 25 hours
        (
            "Europe/Amsterdam",
            "2026-10-25T12:00+01:00",
            timedelta(days=1),
            "2026-10-25T00:00+02:00",
            "2026-10-26T00:00+01:00",
        ),
        # ... at the first midnight, if there are two
        (
            "America/Havana",
            "2025-11-02T12:00-05:00",
            timedelta(days=1),
            "2025-11-02T00:00-04:00",
            "2025-11-03T00:00-05:00",
        ),
        # ... or when the clocks have gone forward, if there is no midnight
        (
            "America/Havana",
            "2025-03-09T12:00-04:00",
            timedelta(days=1),
            "2025-03-09T01:00-04:00",
            "2025-03-10T00:00-04:00",
        ),
    ],
)
def test_floor_and_ceil_to_resolution_around_dst_change(
    tz: str, dt: str, resolution: timedelta, floored: str, ceiled: str
):
    timestamp = pd.Timestamp(dt).tz_convert(tz)
    for snap, expected in (
        (floor_to_resolution, floored),
        (ceil_to_resolution, ceiled),
    ):
        result = snap(timestamp, resolution)
        assert result == pd.Timestamp(expected)
        assert str(result.tz) == tz

        # The same for an index
        index = snap(pd.DatetimeIndex([timestamp]), resolution)
        assert list(index) == [pd.Timestamp(expected)]
        assert str(index.tz) == tz


@pytest.mark.parametrize("tz", ["Europe/Amsterdam", "Asia/Kolkata", "UTC", None])
@pytest.mark.parametrize("resolution", ["5min", "15min", "1h", "6h", "1D"])
def test_floor_and_ceil_to_resolution_match_pandas_away_from_dst_change(
    tz: str | None, resolution: str
):
    index = pd.date_range("2026-07-01", periods=200, freq="37min", tz=tz)
    resolution = pd.Timedelta(resolution).to_pytimedelta()
    pd.testing.assert_index_equal(
        floor_to_resolution(index, resolution), index.floor(resolution)
    )
    pd.testing.assert_index_equal(
        ceil_to_resolution(index, resolution), index.ceil(resolution)
    )


AMSTERDAM = "Europe/Amsterdam"


@pytest.mark.parametrize("tzinfo", [ZoneInfo(AMSTERDAM), tz.gettz(AMSTERDAM)])
@pytest.mark.parametrize(
    "wall_time, fold, expected_utc",
    [
        # Just after the clocks went forward
        ("2026-03-29T03:30", 0, "2026-03-29T01:30Z"),
        # The first and second time it is 02:30 in the night the clocks go back
        ("2026-10-25T02:30", 0, "2026-10-25T00:30Z"),
        ("2026-10-25T02:30", 1, "2026-10-25T01:30Z"),
    ],
)
def test_ensure_absolute_arithmetic_converts_regional_datetimes(
    tzinfo, wall_time, fold, expected_utc
):
    """A plain datetime in a region's timezone keeps its instant, fold and timezone, and then moves by actual time."""
    dt = datetime.fromisoformat(wall_time).replace(tzinfo=tzinfo, fold=fold)

    converted = ensure_absolute_arithmetic(dt)

    expected = pd.Timestamp(expected_utc)
    assert isinstance(converted, pd.Timestamp)
    assert converted.tz_convert("UTC") == expected
    assert converted.fold == fold
    assert converted.tzinfo is tzinfo
    for shift in (timedelta(hours=-2), timedelta(minutes=15), timedelta(hours=2)):
        assert (converted + shift).tz_convert("UTC") == expected + shift


@pytest.mark.parametrize(
    "dt",
    [
        None,
        datetime(2026, 3, 29, 3, 30),
        datetime(2026, 3, 29, 1, 30, tzinfo=timezone.utc),
        datetime(2026, 3, 29, 1, 30, tzinfo=pytz.utc),
        datetime(2026, 3, 29, 1, 30, tzinfo=ZoneInfo("UTC")),
        datetime(2026, 3, 29, 1, 30, tzinfo=tz.tzutc()),
        datetime(2026, 3, 29, 3, 30, tzinfo=timezone(timedelta(hours=2))),
        datetime(2026, 3, 29, 3, 30, tzinfo=pytz.FixedOffset(120)),
        pytz.timezone(AMSTERDAM).localize(datetime(2026, 3, 29, 3, 30)),
        pd.Timestamp("2026-03-29T03:30", tz=AMSTERDAM),
        pd.Timestamp("2026-03-29T03:30+02:00"),
    ],
    ids=repr,
)
def test_ensure_absolute_arithmetic_leaves_other_datetimes_alone(dt):
    """The very same object comes back, so its type and value are unchanged."""
    assert ensure_absolute_arithmetic(dt) is dt
