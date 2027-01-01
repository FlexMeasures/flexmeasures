"""
Utils for dealing with time
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from flask import current_app, has_request_context
from flask_security.core import current_user
from humanize import naturaldate, naturaltime
import numpy as np
import pandas as pd
from pandas.tseries.frequencies import to_offset
import pytz
from dateutil import tz
from timely_beliefs import NominalDuration, format_iso_duration
from timely_beliefs.utils import parse_resolution, resolution_to_offset


def server_now() -> datetime:
    """The current time (timezone aware), converted to the timezone of the FlexMeasures platform."""
    return datetime.now(get_timezone())


def ensure_local_timezone(
    dt: pd.Timestamp | datetime, tz_name: str = "Europe/Amsterdam"
) -> pd.Timestamp | datetime:
    """If no timezone is given, assume the datetime is in the given timezone and make it explicit.
    Otherwise, if a timezone is given, convert to that timezone."""
    if isinstance(dt, datetime):
        if dt.tzinfo is not None:
            return dt.astimezone(tz.gettz(tz_name))
        else:
            return dt.replace(tzinfo=tz.gettz(tz_name))
    if dt.tzinfo is not None:
        return dt.tz_convert(tz_name)
    else:
        return dt.tz_localize(tz_name)


def ensure_absolute_arithmetic(dt: datetime | None) -> datetime | None:
    """Make sure that adding a timedelta to the datetime moves it by that much actual time.

    A plain datetime in a region's timezone from zoneinfo or dateutil is moved on the wall clock instead:
    the result is an hour off across a daylight saving time (DST) transition,
    and it loses its `fold`, so a time in the repeated hour moves to the first occurrence of that hour.
    Subtracting or comparing two such datetimes goes by the wall clock, too.
    With pandas 3, `pd.Timestamp.to_pydatetime` returns such a datetime for any timestamp in a region's timezone.

    Only such a datetime is converted, to a pd.Timestamp of the same instant in the same timezone.
    Anything else is returned as is: a pd.Timestamp, and a datetime that is naive, in UTC, at a fixed offset or in a pytz timezone.

    >>> from zoneinfo import ZoneInfo
    >>> dt = datetime(2026, 3, 29, 3, 30, tzinfo=ZoneInfo("Europe/Amsterdam"))
    >>> (dt - timedelta(hours=1)).astimezone(timezone.utc).isoformat()
    '2026-03-29T01:30:00+00:00'
    >>> (ensure_absolute_arithmetic(dt) - timedelta(hours=1)).astimezone(timezone.utc).isoformat()
    '2026-03-29T00:30:00+00:00'
    """
    if (
        dt is None
        or isinstance(dt, pd.Timestamp)
        or dt.tzinfo is None
        # A pytz timezone holds one fixed offset per datetime, so its arithmetic is absolute already.
        or isinstance(dt.tzinfo, pytz.tzinfo.BaseTzInfo)
        # Without a datetime to go by, only a timezone with a fixed offset knows its offset.
        or dt.tzinfo.utcoffset(None) is not None
    ):
        return dt
    return pd.Timestamp(dt)


def as_server_time(dt: datetime) -> datetime:
    """The datetime represented in the timezone of the FlexMeasures platform.
    If dt is naive, we assume it is UTC time.
    """
    return naive_utc_from(dt).replace(tzinfo=pytz.utc).astimezone(get_timezone())


def as_user_time(dt: datetime | None) -> datetime | None:
    """The datetime represented in the timezone of the user making the request.

    If dt is naive, we assume it is UTC time, as columns without a timezone store it.
    Outside a request (such as in the CLI), or for a user without a known timezone,
    this is the timezone of the FlexMeasures platform.
    """
    if dt is None:
        return None
    timezone = get_timezone(of_user=has_request_context())
    return naive_utc_from(dt).replace(tzinfo=pytz.utc).astimezone(timezone)


def as_user_time_isoformat(dt: datetime | None) -> str | None:
    """An ISO-formatted string of the datetime in the timezone of the user making the request (see as_user_time)."""
    user_time = as_user_time(dt)
    return user_time.isoformat() if user_time is not None else None


def localized_datetime(dt: datetime) -> datetime:
    """
    Localise a datetime to the timezone of the FlexMeasures platform.
    Note: this will change nothing but the tzinfo field.
    """
    return get_timezone().localize(naive_utc_from(dt))


def naive_utc_from(dt: datetime) -> datetime:
    """
    Return a naive datetime, that is localised to UTC if it has a timezone.
    If dt is naive, we assume it is already in UTC time.
    """
    if not hasattr(dt, "tzinfo") or dt.tzinfo is None:
        # let's hope this is the UTC time you expect
        return dt
    else:
        return dt.astimezone(pytz.utc).replace(tzinfo=None)


def as_utc_isoformat(dt: datetime | None) -> str | None:
    """Return an ISO-formatted UTC datetime string.

    If dt is naive, assume it already represents UTC time.
    """
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def tz_index_naively(
    data: pd.DataFrame | pd.Series | pd.DatetimeIndex,
) -> pd.DataFrame | pd.Series | pd.DatetimeIndex:
    """Turn any DatetimeIndex into a tz-naive one, then return. Useful for bokeh, for instance."""
    if isinstance(data, pd.DatetimeIndex):
        return data.tz_localize(tz=None)
    if hasattr(data, "index") and isinstance(data.index, pd.DatetimeIndex):
        # TODO: if index is already naive, don't
        data.index = data.index.tz_localize(tz=None)
    return data


def localized_datetime_str(dt: datetime, dt_format: str = "%Y-%m-%d %I:%M %p") -> str:
    """
    Localise a datetime to the timezone of the FlexMeasures platform.
    If no datetime is passed in, use server_now() as basis.

    Hint: This can be set as a jinja filter, so we can display local time in the app, e.g.:
    app.jinja_env.filters['localized_datetime'] = localized_datetime_str
    """
    if dt is None:
        dt = server_now()
    return as_server_time(dt).strftime(dt_format)


def naturalized_datetime_str(
    dt: datetime | str | None, now: datetime | None = None
) -> str:
    """
    Naturalise a datetime object (into a human-friendly string).
    The dt parameter (as well as the now parameter if you use it)
    can be either naive or tz-aware. We assume UTC in the naive case.
    If dt parameter is a string it is expected to look like 'Sun, 28 Apr 2024 08:55:58 GMT'.
    String format is supported for case when we make json from internal api response
    e.g ui/crud/users auditlog router

    We use the `humanize` library to generate a human-friendly string.
    If dt is not longer ago than 24 hours, we use humanize.naturaltime (e.g. "3 hours ago"),
    otherwise humanize.naturaldate (e.g. "one week ago")

    Hint: This can be set as a jinja filter, so we can display local time in the app, e.g.:
    app.jinja_env.filters['naturalized_datetime'] = naturalized_datetime_str
    """
    if dt is None:
        return "never"
    if isinstance(dt, str):
        dt = datetime.strptime(dt, "%a, %d %b %Y %H:%M:%S %Z")
    if now is None:
        now = datetime.now(timezone.utc)
    naive_utc_now = naive_utc_from(now)

    # Convert or localize to utc
    if dt.tzinfo is None:
        utc_dt = pd.Timestamp(dt).tz_localize("utc")
    else:
        utc_dt = pd.Timestamp(dt).tz_convert("utc")

    # decide which humanize call to use for naturalization
    if naive_utc_from(utc_dt) >= naive_utc_now - timedelta(hours=24):
        # return natural time (naive utc dt with respect to naive utc now)
        return naturaltime(
            utc_dt.replace(tzinfo=None),
            when=naive_utc_now,
        )
    else:
        # return natural date in the user's timezone
        local_dt = utc_dt.tz_convert(get_timezone(of_user=True))
        return naturaldate(local_dt)


def typical_length(resolution: timedelta | NominalDuration) -> timedelta:
    """How long an event with the given resolution lasts, on average.

    An absolute duration has just one length, but a calendar day with a clock change is an hour shorter or longer than 24 hours, and months differ, too.
    So use this only where an average will do, such as to order resolutions or to space out a chart, and not to find out when an event ends:
    for that, add the resolution to the start of the event, in the timezone of the sensor (see ``add_resolution`` in timely-beliefs).
    """
    if not isinstance(resolution, NominalDuration):
        return resolution
    average_month = timedelta(days=365.2425) / 12
    return (
        resolution.months * average_month
        + timedelta(days=resolution.days)
        + resolution.time
    )


def hours_per_event(
    event_starts: pd.Index, resolution: timedelta | NominalDuration
) -> float | np.ndarray:
    """How many hours each event lasts: one number, or one per event if these do not all last equally long.

    :param event_starts: the start of each event, in the timezone whose calendar applies, or an index with a level "event_start"
    """
    if not isinstance(resolution, NominalDuration):
        return resolution / timedelta(hours=1)
    if isinstance(event_starts, pd.MultiIndex):
        event_starts = event_starts.get_level_values("event_start")
    return (resolution.anchor(event_starts) / pd.Timedelta(hours=1)).to_numpy()


def to_scheduling_resolution(
    resolution: timedelta | NominalDuration | None,
) -> timedelta | None:
    """The resolution to schedule at, for a sensor with the given resolution.

    A schedule consists of time steps of equal length, which calendar days (or months) are not.
    So for these, we schedule by the hour, and let the schedule be resampled to the resolution of the sensor when it is saved.
    """
    if isinstance(resolution, NominalDuration):
        return timedelta(hours=1)
    return resolution


def floor_to_event_start(
    dt: datetime, resolution: timedelta | NominalDuration, timezone: str
) -> pd.Timestamp:
    """Floor a datetime to the start of an event.

    Calendar days start at midnight in the given timezone, and calendar months, quarters and years at midnight on their first day.
    Absolute durations are floored on the clock of the datetime itself (see ``floor_to_resolution``).
    """
    dt = pd.Timestamp(dt)
    if not isinstance(resolution, NominalDuration):
        return floor_to_resolution(dt, resolution)
    day = dt.tz_convert(timezone).tz_localize(None).normalize()
    if resolution.months:
        months_since_new_year = day.month - 1
        # Counting from the start of the year only makes sense if a whole number of these periods fits in it
        if resolution.months % 12 == 0:
            months_since_period = months_since_new_year
        elif 12 % resolution.months == 0:
            months_since_period = months_since_new_year % resolution.months
        else:
            months_since_period = 0
        day = day.replace(day=1) - pd.DateOffset(months=months_since_period)
    return day.tz_localize(timezone, ambiguous=True, nonexistent="shift_forward")


def resolution_to_hour_factor(resolution: str | timedelta) -> float:
    """Return the factor with which a value needs to be multiplied in order to get the value per hour,
    e.g. 10 MW at a resolution of 15min are 2.5 MWh per time step.

    :param resolution: timedelta or pandas offset such as "15min" or "h"
    """
    if isinstance(resolution, timedelta):
        return resolution / timedelta(hours=1)
    return pd.Timedelta(resolution).to_pytimedelta() / timedelta(hours=1)


def decide_resolution(start: datetime | None, end: datetime | None) -> str:
    """
    Decide on a practical resolution given the length of the selected time period.
    Useful for querying or plotting.
    """
    if start is None or end is None:
        return "15min"  # default if we cannot tell period
    period_length = end - start
    if period_length > timedelta(weeks=16):
        resolution = "7D"  # So upon switching from days to weeks, you get at least 16 data points
    elif period_length > timedelta(days=14):
        resolution = "1D"  # So upon switching from hours to days, you get at least 14 data points
    elif period_length > timedelta(hours=48):
        resolution = "1h"  # So upon switching from 15min to hours, you get at least 48 data points
    elif period_length > timedelta(hours=8):
        resolution = "15min"
    else:
        resolution = "5min"  # we are (currently) not going lower than 5 minutes
    return resolution


def get_timezone(of_user=False) -> pytz.BaseTzInfo:
    """Return the FlexMeasures timezone, or if desired try to return the timezone of the current user."""
    default_timezone = pytz.timezone(
        current_app.config.get("FLEXMEASURES_TIMEZONE", "")
    )
    if not of_user:
        return default_timezone
    if current_user.is_anonymous:
        return default_timezone
    if current_user.timezone not in pytz.common_timezones:
        return default_timezone
    return pytz.timezone(current_user.timezone)


def round_to_closest_quarter(dt: datetime) -> datetime:
    new_hour = dt.hour
    new_minute = 15 * round((float(dt.minute) + float(dt.second) / 60) / 15)
    if new_minute == 60:
        new_hour += 1
        new_minute = 0
    return datetime(dt.year, dt.month, dt.day, new_hour, new_minute, tzinfo=dt.tzinfo)


def round_to_closest_hour(dt: datetime) -> datetime:
    if dt.minute >= 30:
        return datetime(dt.year, dt.month, dt.day, dt.hour + 1, tzinfo=dt.tzinfo)
    else:
        return datetime(dt.year, dt.month, dt.day, dt.hour, tzinfo=dt.tzinfo)


def get_most_recent_quarter() -> datetime:
    now = server_now()
    return now.replace(minute=now.minute - (now.minute % 15), second=0, microsecond=0)


def get_most_recent_hour() -> datetime:
    now = server_now()
    return now.replace(minute=now.minute - (now.minute % 60), second=0, microsecond=0)


def get_most_recent_clocktime_window(
    window_size_in_minutes: int,
    now: datetime | None = None,
    grace_period_in_seconds: int | None = 0,
) -> tuple[datetime, datetime]:
    """
    Calculate a recent time window, returning a start and end minute so that
    a full hour can be filled with such windows, e.g.:

    Calling this function at 15:01:xx with window size 5 -> (14:55:00, 15:00:00)
    Calling this function at 03:36:xx with window size 15 -> (03:15:00, 03:30:00)

    We can demand a grace period (of x seconds) to have passed before we are ready to accept that we're in a new window:
    Calling this function at 15:00:16 with window size 5 and grace period of 30 seconds -> (14:50:00, 14:55:00)

    window_size_in_minutes is assumed to > 0 and < = 60, and a divisor of 60 (1, 2, ..., 30, 60).

    If now is not given, the current server time is used.
    if now / the current time lies within a boundary minute (e.g. 15 when window_size_in_minutes=5),
    then the window is not deemed over and the previous one is returned (in this case, [5, 10])

    Returns two datetime objects. They'll be in the timezone (if given) of the now parameter,
    or in the server timezone (see FLEXMEASURES_TIMEZONE setting).
    """
    assert window_size_in_minutes > 0
    assert 60 % window_size_in_minutes == 0
    if now is None:
        now = server_now()
    last_full_minute = now.replace(second=0, microsecond=0)
    if (
        grace_period_in_seconds is not None
        and grace_period_in_seconds > 0
        and (now - last_full_minute).seconds < grace_period_in_seconds
    ):
        last_full_minute -= timedelta(minutes=1 + grace_period_in_seconds // 60)
    last_round_minute = last_full_minute.minute - (
        last_full_minute.minute % window_size_in_minutes
    )
    begin_time = last_full_minute.replace(minute=last_round_minute) - timedelta(
        minutes=window_size_in_minutes
    )
    end_time = begin_time + timedelta(minutes=window_size_in_minutes)
    return begin_time, end_time


def get_first_day_of_next_month() -> datetime:
    """The first day of the next month in UTC, at the current time of day."""
    return (datetime.now(timezone.utc).replace(day=1) + timedelta(days=32)).replace(
        day=1
    )


def timedelta_to_pandas_freq_str(resolution: timedelta) -> str:
    return to_offset(resolution).freqstr


def duration_isoformat(duration: timedelta | NominalDuration) -> str:
    """Adapted version of isodate.duration_isoformat for formatting a datetime.timedelta.

    The difference is that absolute days are not formatted as nominal days: a timedelta of one day becomes PT24H, and only a NominalDuration becomes P1D.
    Workaround for https://github.com/gweis/isodate/issues/74.
    """
    if isinstance(duration, NominalDuration):
        return format_iso_duration(duration)
    ret = []
    usecs = abs(
        (duration.days * 24 * 60 * 60 + duration.seconds) * 1000000
        + duration.microseconds
    )
    seconds, usecs = divmod(usecs, 1000000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours or minutes or seconds or usecs:
        ret.append("T")
        if hours:
            ret.append("%sH" % hours)
        if minutes:
            ret.append("%sM" % minutes)
        if seconds or usecs:
            if usecs:
                ret.append(("%d.%06d" % (seconds, usecs)).rstrip("0"))
            else:
                ret.append("%d" % seconds)
            ret.append("S")
    # at least one component has to be there.
    repl = ret and "".join(ret) or "T0H"
    return re.sub("%P", repl, "P%P")


def exact_duration_str(duration: timedelta) -> str:
    """Say how long a duration is in whole hours or minutes, exactly, which a rounded duration such as humanize's would not.

    For example, 6 hours is "6 hours" and 90 minutes is "90 minutes".
    Seconds are left out.
    """
    minutes = int(duration.total_seconds() // 60)
    if minutes % 60 == 0:
        hours = minutes // 60
        return "1 hour" if hours == 1 else f"{hours} hours"
    return "1 minute" if minutes == 1 else f"{minutes} minutes"


def determine_minimum_resampling_resolution(
    event_resolutions: list[timedelta | NominalDuration],
    fallback_resolution: timedelta = timedelta(0),
) -> timedelta | NominalDuration:
    """Return minimum non-zero event resolution, or return the fallback_resolution if none of the event resolutions is non-zero.

    Resolutions are ordered by their typical length, and out of 24 hours and a calendar day, the first one listed is returned.

    :param fallback_resolution: Resolution to fall back on in case of no non-zero event resolutions, defaults to 0 hours.
    """
    condition = list(
        event_resolution
        for event_resolution in event_resolutions
        if event_resolution > timedelta(0)
    )
    return min(condition, key=typical_length) if condition else fallback_resolution


def to_http_time(dt: pd.Timestamp | datetime) -> str:
    """Formats datetime using the Internet Message Format fixdate.

    >>> to_http_time(pd.Timestamp("2022-12-13 14:06:23Z"))
    'Tue, 13 Dec 2022 14:06:23 GMT'

    References
    ----------
    IMF-fixdate: https://www.rfc-editor.org/rfc/rfc7231#section-7.1.1.1
    """
    return dt.strftime("%a, %d %b %Y %H:%M:%S GMT")


def get_max_planning_horizon(resolution: timedelta) -> timedelta | None:
    """Determine the maximum planning horizon for the given sensor resolution."""
    max_planning_horizon = current_app.config.get("FLEXMEASURES_MAX_PLANNING_HORIZON")
    if isinstance(max_planning_horizon, int):
        # Config setting specifies maximum number of planning steps
        max_planning_horizon *= typical_length(resolution)
    return max_planning_horizon


def _add_calendar_days(dt: pd.Timestamp, days: pd.offsets.Day) -> pd.Timestamp:
    """Add days as calendar days, i.e. to the same local wall-clock time, also across a DST transition.

    Where that wall-clock time is ambiguous or does not exist, add exactly 24 hours per day instead.
    """
    if dt.tz is None:
        return dt + days
    result = (dt.tz_localize(None) + days).tz_localize(
        dt.tz, ambiguous="NaT", nonexistent="NaT"
    )
    if result is pd.NaT:
        return dt + pd.Timedelta(days=days.n)
    return result


def _floor_on_wall_clock(dt: pd.Timestamp, freq: str) -> pd.Timestamp:
    """Floor a timestamp on its local wall clock, e.g. to find the begin of its local day or hour.

    Within the hour that occurs twice, the begin of the same occurrence is found,
    and a day that begins in a DST gap begins when the gap ends.
    """
    if dt.tz is None:
        return dt.floor(freq)  # time-code-ok: this timestamp has no timezone
    return (
        dt.tz_localize(None)
        .floor(freq)
        .tz_localize(dt.tz, ambiguous=bool(dt.dst()), nonexistent="shift_forward")
    )


def floor_to_resolution(
    dt: pd.Timestamp | pd.DatetimeIndex, resolution: timedelta
) -> pd.Timestamp | pd.DatetimeIndex:
    """Floor to a multiple of the resolution, also next to a DST transition.

    See `_snap_to_resolution` for how this differs from pandas' own ``floor``.
    """
    return _snap_to_resolution(dt, resolution, "floor")


def ceil_to_resolution(
    dt: pd.Timestamp | pd.DatetimeIndex, resolution: timedelta
) -> pd.Timestamp | pd.DatetimeIndex:
    """Ceil to a multiple of the resolution, also next to a DST transition.

    See `_snap_to_resolution` for how this differs from pandas' own ``ceil``.
    """
    return _snap_to_resolution(dt, resolution, "ceil")


def _snap_to_resolution(
    dt: pd.Timestamp | pd.DatetimeIndex, resolution: timedelta, method: str
) -> pd.Timestamp | pd.DatetimeIndex:
    """Floor or ceil to a multiple of the resolution, keeping the timezone.

    Pandas does so on the local wall clock, and then looks up which time that was.
    That raises if the wall-clock time occurs twice or not at all, and it makes ``ceil`` skip the second pass through an hour that occurs twice.

    Here, we keep to the UTC offset at the given time, as if it were given with that fixed offset,
    so the result is always less than one resolution away.
    A resolution of whole days still snaps to local midnights.
    """
    if dt.tz is None:
        return getattr(dt, method)(resolution)
    wall_clock = dt.tz_localize(None)
    snapped = getattr(wall_clock, method)(resolution)
    if resolution and resolution % timedelta(days=1) == timedelta(0):
        # A day starts at the first of two midnights, or when the DST gap ends if it has no midnight.
        first = True if isinstance(dt, pd.Timestamp) else np.ones(len(dt), dtype=bool)
        return snapped.tz_localize(dt.tz, ambiguous=first, nonexistent="shift_forward")
    utc_offset = wall_clock - dt.tz_convert("UTC").tz_localize(None)
    return (snapped - utc_offset).tz_localize("UTC").tz_convert(dt.tz)


def to_calendar_offset(
    resolution: timedelta | NominalDuration | str | pd.DateOffset,
) -> pd.DateOffset:
    """Turn a resolution into the offset that date ranges and resampling step by.

    Only a resolution with calendar units (a NominalDuration such as P1D, or text such as "1D") steps through the calendar.
    A timedelta is a fixed amount of time, so timedelta(days=1) steps by 24 hours, like PT24H.
    Offsets pass through unchanged (such as a Day or a MonthBegin).
    """
    if isinstance(resolution, pd.DateOffset):
        return resolution
    if isinstance(resolution, str):
        try:
            resolution = parse_resolution(resolution)
        except (TypeError, ValueError):
            return to_offset(resolution)
    return to_offset(resolution_to_offset(resolution))


# Offset aliases that pandas 3 no longer accepts, with the aliases that pandas 2.2 introduced to replace them.
# Offset chains stored or scripted before pandas 3, such as an automation's "start-offset", may still use them.
PANDAS_2_OFFSET_ALIASES = {
    "H": "h",
    "BH": "bh",
    "CBH": "cbh",
    "T": "min",
    "S": "s",
    "L": "ms",
    "U": "us",
    "N": "ns",
    "M": "ME",
    "BM": "BME",
    "SM": "SME",
    "Q": "QE",
    "BQ": "BQE",
    "A": "YE",
    "Y": "YE",
    "BA": "BYE",
    "BY": "BYE",
    "AS": "YS",
    "BAS": "BYS",
    "CBM": "CBME",
}
# A renamed alias wherever it stands on its own: after a number or a sign, in a compound such as "1H30T", or before an anchor such as "-JAN";
# not inside another alias, nor where it is part of an offset's options, such as the "N" in "RE-N-DEC-MON".
_PANDAS_2_OFFSET_ALIAS = re.compile(
    r"(?<![A-Za-z])(?<![A-Za-z]-)("
    + "|".join(sorted(PANDAS_2_OFFSET_ALIASES, key=len, reverse=True))
    + r")(?![A-Za-z])"
)
# Pandas 2 also read anchors in lowercase, such as "Q-jan"; pandas 3 refuses them.
_LOWERCASE_ANCHOR = re.compile(r"(?<=[A-Za-z])-([a-z]{3})$")


def parse_offset(offset: str) -> pd.DateOffset:
    """Read a single Pandas offset string, such as "-1h", also where it is spelled as before pandas 3, such as "-1H".

    Pandas 3 refuses the aliases it renamed, so "-1H" reads as "-1h", "1M" as "1ME", "1H30T" as "1h30min" and "Q-jan" as "QE-JAN".

    :raises ValueError: if the string is no Pandas offset in either spelling.
    """
    given = offset.strip()
    offset = _PANDAS_2_OFFSET_ALIAS.sub(
        lambda match: PANDAS_2_OFFSET_ALIASES[match.group(1)], given
    )
    offset = _LOWERCASE_ANCHOR.sub(lambda match: "-" + match.group(1).upper(), offset)
    try:
        return to_offset(offset)
    except ValueError:
        raise ValueError(
            f"'{given}' is not a valid Pandas offset string (nor 'DB'/'HB')."
        ) from None


def apply_offset_chain(
    dt: pd.Timestamp | datetime, offset_chain: str
) -> pd.Timestamp | datetime:
    """Apply an offset chain to a date.

    An offset chain consist of multiple (pandas) offset strings separated by commas. Moreover,
    this function implements the offset string "DB", which stands for Day Begin, to
    get a date from a datetime, i.e. removing time details finer than a day.

    Days are calendar days in the timestamp's own timezone,
    so "1D,DB" is the start of the next local day, also across a DST transition.
    Where the same wall-clock time a day later is ambiguous or does not exist, a day is exactly 24 hours.

    Offsets may also be spelled as before pandas 3, such as "-1H" (see `parse_offset`).

    Args:
        dt (pd.Timestamp | datetime)
        offset_chain (str)

    Returns:
        pd.Timestamp | datetime (same type as given dt)

    Raises:
        ValueError: if an offset is none of these, rather than skip it, which would silently move the result (empty ones are skipped).
    """

    if len(offset_chain) == 0:
        return dt

    # We need a Pandas structure to apply the offsets
    if isinstance(dt, datetime):
        _dt = pd.Timestamp(dt)
    elif isinstance(dt, pd.Timestamp):
        _dt = dt
    else:
        raise TypeError()

    # Apply the offsets
    for offset in offset_chain.split(","):
        offset = offset.strip()
        if offset == "":
            continue
        if offset.lower() == "db":  # db = day begin
            _dt = _floor_on_wall_clock(_dt, "D")
            continue
        if offset.lower() == "hb":  # hb = hour begin
            _dt = _floor_on_wall_clock(_dt, "h")
            continue
        pandas_offset = parse_offset(offset)
        if isinstance(pandas_offset, pd.offsets.Day):
            # Before Pandas 3, a Day offset is a fixed 24 hours
            _dt = _add_calendar_days(_dt, pandas_offset)
        else:
            _dt += pandas_offset

    # Return output in the same type as the input (a pd.Timestamp is also a datetime, so check for it first)
    if isinstance(dt, pd.Timestamp):
        return _dt
    return _dt.to_pydatetime()


def to_utc_timestamp(value):
    """
    Convert a datetime object or string to a UTC timestamp (seconds since epoch).

    The dt parameter can be either naive or tz-aware. We assume UTC in the naive case.
    If dt parameter is a string, it is expected to look like 'Sun, 28 Apr 2024 08:55:58 GMT'.
    String format is supported for cases when we process JSON from internal API responses,
    e.g., ui/crud/users auditlog router.


    Returns:
    - Float: seconds since Unix epoch (1970-01-01 00:00:00 UTC)
    - None: if input is None


    Hint: This can be set as a jinja filter to display UTC timestamps in the app, e.g.:
    app.jinja_env.filters['to_utc_timestamp'] = to_utc_timestamp

    Example usage:
    >>> to_utc_timestamp(datetime(2024, 4, 28, 8, 55, 58))
    1714294558.0
    >>> to_utc_timestamp("Sun, 28 Apr 2024 08:55:58 GMT")
    1714294558.0
    >>> to_utc_timestamp(None)
    """
    if value is None:
        return None
    if isinstance(value, str):
        # Parse string datetime in the format 'Tue, 13 Dec 2022 14:06:23 GMT'
        try:
            value = datetime.strptime(value, "%a, %d %b %Y %H:%M:%S %Z")
        except ValueError:
            # Return None or raise an error if the string is in an unexpected format
            return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            # If naive, assume UTC
            value = pd.Timestamp(value).tz_localize("utc")
        else:
            # Convert to UTC if already timezone-aware
            value = pd.Timestamp(value).tz_convert("utc")

    # Return Unix timestamp (seconds since epoch)
    return value.timestamp()


def truncated_integer_epochs(ns: np.ndarray, divisor: int) -> np.ndarray:
    """Convert int64 nanosecond values to integer epoch units (ns / divisor),
    truncating toward zero.

    Note that floor division would round negative values with a remainder
    (e.g. a belief horizon of -0.5s) away from zero instead, unlike
    int(td.total_seconds()).
    """
    quotients, remainders = np.divmod(ns, divisor)
    quotients[(remainders != 0) & (ns < 0)] += 1
    return quotients


def with_epoch_milliseconds(df: pd.DataFrame) -> pd.DataFrame:
    """Replace datetime and timedelta columns with integer milliseconds, truncated toward zero, keeping missing values missing.

    DataFrame.to_json wrote such columns like this by default, but pandas 3.1 deprecates that date format.
    Converting them ourselves keeps the JSON we send unchanged.
    """
    df = df.copy()
    for column, dtype in df.dtypes.items():
        values = df[column]
        if pd.api.types.is_datetime64_any_dtype(dtype):
            if values.dt.tz is not None:
                values = values.dt.tz_convert("UTC").dt.tz_localize(None)
            ns = values.to_numpy(dtype="datetime64[ns]").view("int64")
        elif pd.api.types.is_timedelta64_dtype(dtype):
            ns = values.to_numpy(dtype="timedelta64[ns]").view("int64")
        else:
            continue
        milliseconds = pd.array(truncated_integer_epochs(ns, 1_000_000), dtype="Int64")
        milliseconds[values.isna().to_numpy()] = pd.NA
        df[column] = milliseconds
    return df
