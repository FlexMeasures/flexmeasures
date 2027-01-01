---
applyTo: "**/*.py"
---
# Timezone-Aware Datetimes

FlexMeasures treats naive datetimes as an error. All datetime objects must be timezone-aware.

## Creating datetimes

```python
# ✅ Correct: always timezone-aware
from datetime import datetime, timezone
dt = datetime(2024, 1, 15, 10, 0, 0, tzinfo=timezone.utc)

# ❌ Wrong: naive datetime
dt = datetime(2024, 1, 15, 10, 0, 0)
```

## The timezone of the server's operating system

CI and our Docker image run in UTC, so code that depends on the timezone of the operating system passes there, and goes wrong on other servers.
The pre-commit hook `check-time-code` flags these:

```python
# ✅ Correct
now = server_now()  # in FLEXMEASURES_TIMEZONE
as_server_time(user.last_login_at)  # takes a datetime without a timezone to be in UTC, as we store it
naturaltime(user.last_login_at, when=naive_utc_from(server_now()))

# ❌ Wrong: each uses the timezone of the operating system
now = datetime.now()
naive_utc_from(dt).astimezone(get_timezone())
naturaltime(user.last_login_at)
```

## Pandas DatetimeIndex

```python
# ✅ Correct: localize naive index
index = index.tz_localize("Europe/Amsterdam")

# ✅ Correct: convert aware index to different timezone
index = index.tz_convert("Europe/Amsterdam")

# ❌ Wrong: arithmetic on timezone-naive index near DST transitions
```

## Timezone configuration

| Setting | Purpose |
|---------|---------|
| `FLEXMEASURES_TIMEZONE` | Platform-wide default (default: `"Asia/Seoul"`) |
| `current_user.timezone` | User-specific timezone |
| `sensor.timezone` | Sensor-specific timezone for event timestamps |

## Nominal durations (ISO 8601)

Nominal durations like `P1M` (one month) cannot be converted to a `timedelta` without a reference datetime. Always pass a start datetime when grounding nominal durations:

```python
# ❌ Wrong: P1M has no fixed length
delta = isodate.parse_duration("P1M")  # returns isodate.Duration, not timedelta

# ✅ Correct: ground nominal duration to a calendar date
start = datetime(2024, 1, 1, tzinfo=timezone.utc)
end = start + isodate.parse_duration("P1M")  # Jan 1 + 1 month = Feb 1
```

## DST transitions

- Spring forward / fall back transitions cause off-by-one-hour bugs.
- When iterating over hourly slots, use `pd.date_range` with `freq` rather than adding `timedelta(hours=1)` in a loop.
- Round times with `floor_to_resolution` and `ceil_to_resolution` (in `flexmeasures/utils/time_utils.py`), or in UTC.
  In a region's timezone, pandas' own `floor`, `ceil` and `round` raise an error for times in the hour that occurs twice.
  The pre-commit hook `check-time-code` flags them.
  Where a flagged line is fine as it is, say why in a comment: `# time-code-ok: <reason>`.
- Test DST boundary cases explicitly (e.g., `Europe/Amsterdam` on last Sunday of March and October).

## pandas 3 hands back zoneinfo timezones

`pyproject.toml` allows `pandas>=2.2.1` with no upper bound, so code must work on pandas 2.x and 3.x.
pandas 2.x hands back pytz timezones (`Timestamp.tz`, `Timestamp.to_pydatetime()`); pandas 3 hands back `zoneinfo` ones. Two consequences:

1. **Subtracting two Python datetimes that share one `zoneinfo` timezone uses wall-clock time**, not the time that passed.
   Across a DST transition, a day can then come out as 24 hours instead of 23 or 25.
   pytz hid this, because each localized datetime carries its own fixed-offset tzinfo.
   Subtract the `pd.Timestamp`s instead, which pandas always computes on the underlying instants:

   ```python
   start = pd.Timestamp("2026-03-29", tz="Europe/Amsterdam")  # the day the clocks go forward
   end = start + pd.DateOffset(days=1)

   # ❌ Wrong on pandas 3: 1 day, 0:00:00
   end.to_pydatetime() - start.to_pydatetime()

   # ✅ Correct on pandas 2 and 3: 23:00:00
   (end - start).to_pytimedelta()
   ```

2. **An unknown timezone raises `zoneinfo.ZoneInfoNotFoundError`, not `pytz.exceptions.UnknownTimeZoneError`.**
   Catch both where either library may be the one parsing (both subclass `KeyError`).

To check behaviour on a given pandas version without changing your environment, use e.g.
`uv run --no-project --with "pandas==3.*" python probe.py`.

## Documentation examples

All code examples in documentation must use timezone-aware datetimes:

```python
# ✅ In docs
from datetime import datetime, timezone
start_time = datetime(2024, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
```

Never show a naive `datetime(...)` call in user-facing documentation or in log statements.
