"""How an automation resolves the window each of its runs covers, from offsets and a duration."""

from datetime import datetime, timezone

import pandas as pd
import pytest
from marshmallow import ValidationError

from flexmeasures.data.services.automations import (
    prepare_report_parameters,
    resolve_automation_window,
    validate_automation_window,
)

# A run due at noon in Amsterdam, on the Friday before daylight saving time starts.
SCHEDULED_AT = datetime(2026, 3, 27, 11, 0, tzinfo=timezone.utc)
TIMEZONE = "Europe/Amsterdam"


@pytest.mark.parametrize(
    "timing, expected_start, expected_duration",
    [
        # tomorrow, as a start and a duration.
        (
            {"start-offset": "1D,DB", "duration": "P1D"},
            "2026-03-28T00:00:00+01:00",
            "P1D",
        ),
        # the day after tomorrow, as two offsets: the day the clocks go forward, which lasts 23 hours.
        (
            {"start-offset": "2D,DB", "end-offset": "3D,DB"},
            "2026-03-29T00:00:00+01:00",
            "PT23H",
        ),
        # tomorrow, as an end and a duration.
        (
            {"end-offset": "2D,DB", "duration": "P1D"},
            "2026-03-28T00:00:00+01:00",
            "P1D",
        ),
    ],
)
def test_schedule_automation_window_follows_its_offsets(
    app, timing, expected_start, expected_duration
):
    """A schedule's window is a start and a duration, whichever two of the three fields describe it."""
    message = resolve_automation_window(
        timing,
        "scheduling",
        TIMEZONE,
        SCHEDULED_AT,
    )
    assert "start-offset" not in message and "end-offset" not in message
    assert pd.Timestamp(message["start"]) == pd.Timestamp(expected_start)
    assert message["duration"] == expected_duration


def test_forecast_automation_window_is_believed_when_it_is_computed(
    app, freeze_server_now
):
    """An offset sets the forecast's start, and a forecast with a start is believed at that start, unless given a prior.

    An automation's forecast is computed at the run time, so that is when it is believed, as it would be without offsets.
    """
    freeze_server_now(datetime(2026, 3, 27, 11, 0, 30, tzinfo=timezone.utc))
    message = resolve_automation_window(
        {"sensor": 1, "start-offset": "1D,DB", "end-offset": "2D,DB"},
        "forecasting",
        TIMEZONE,
        SCHEDULED_AT,
    )
    assert pd.Timestamp(message["start"]) == pd.Timestamp("2026-03-28T00:00:00+01:00")
    assert pd.Timestamp(message["end"]) == pd.Timestamp("2026-03-29T00:00:00+01:00")
    assert "duration" not in message
    assert pd.Timestamp(message["prior"]) == pd.Timestamp("2026-03-27T11:00:30+00:00")


@pytest.mark.parametrize(
    "timing",
    [{}, {"start-offset": "1D,DB", "end-offset": "2D,DB"}],
    ids=["without offsets", "with offsets"],
)
def test_a_forecast_automation_ignores_data_recorded_after_its_run(
    app, freeze_server_now, timing
):
    """A forecast automation's run gets a prior of the run time, so a job which only runs later forecasts with the data the run had.

    A prior the run already carries, such as the one it pinned on its first attempt, is kept.
    """
    freeze_server_now(datetime(2026, 3, 27, 11, 0, 30, tzinfo=timezone.utc))
    message = resolve_automation_window(
        {"sensor": 1, **timing}, "forecasting", TIMEZONE, SCHEDULED_AT
    )
    assert pd.Timestamp(message["prior"]) == pd.Timestamp("2026-03-27T11:00:30+00:00")

    pinned_prior = "2026-03-27T10:00:05+00:00"
    message = resolve_automation_window(
        {"sensor": 1, "prior": pinned_prior, **timing},
        "forecasting",
        TIMEZONE,
        SCHEDULED_AT,
    )
    assert message["prior"] == pinned_prior


def test_a_delayed_run_still_covers_the_window_it_was_due_for(app, freeze_server_now):
    """Offsets apply to the claimed cron occurrence, so a run that only happens after midnight still schedules the day it was due for."""
    freeze_server_now(datetime(2026, 3, 27, 23, 30, tzinfo=timezone.utc))
    message = resolve_automation_window(
        {"start-offset": "1D,DB", "duration": "P1D"},
        "scheduling",
        TIMEZONE,
        SCHEDULED_AT,
    )
    assert pd.Timestamp(message["start"]) == pd.Timestamp("2026-03-28T00:00:00+01:00")


def test_without_offsets_the_data_generators_own_defaults_apply(app):
    """Without offsets, nothing is resolved, so a forecast or schedule starts at the run time, which keeps a caught-up run current."""
    parameters = {"duration": "PT12H"}
    assert (
        resolve_automation_window(parameters, "scheduling", TIMEZONE, SCHEDULED_AT)
        == parameters
    )


@pytest.mark.parametrize(
    "timing",
    [
        {"start-offset": "-1D,DB", "end-offset": "DB"},
        {"start-offset": "-1D,DB", "duration": "P1D"},
        {"end-offset": "DB", "duration": "P1D"},
    ],
)
def test_report_automation_window_takes_a_duration_for_either_offset(app, timing):
    """A report's window is a start and an end, whichever two of the three fields describe it."""
    message = prepare_report_parameters(
        timing, "0 12 * * *", TIMEZONE, scheduled_at=SCHEDULED_AT
    )
    assert pd.Timestamp(message["start"]) == pd.Timestamp("2026-03-26T00:00:00+01:00")
    assert pd.Timestamp(message["end"]) == pd.Timestamp("2026-03-27T00:00:00+01:00")
    assert "duration" not in message


@pytest.mark.parametrize(
    "automation_type, timing, error",
    [
        (
            "scheduling",
            {"start-offset": "DB", "end-offset": "1D,DB", "duration": "P1D"},
            "not all three",
        ),
        ("forecasting", {"end-offset": "1D,DB"}, "along with an 'end-offset'"),
        ("scheduling", {"end-offset": "1D,DB"}, "along with an 'end-offset'"),
        (
            "reporting",
            {"duration": "P1D"},
            "along with a report automation's 'duration'",
        ),
        ("reporting", {"end-offset": "DB", "duration": "one day"}, "Invalid duration"),
        ("forecasting", {"start-offset": "P1D"}, "Invalid start-offset"),
        (
            "scheduling",
            {"start-offset": "1D,DB", "duration": "PT0H"},
            "must be positive",
        ),
        ("reporting", {"end-offset": "DB", "duration": "-P1D"}, "must be positive"),
        ("forecasting", {"start-offset": "DB", "duration": "-P1M"}, "must be positive"),
    ],
)
def test_a_window_the_runs_cannot_resolve_is_refused(automation_type, timing, error):
    with pytest.raises(ValidationError, match=error):
        validate_automation_window(timing, automation_type)


@pytest.mark.parametrize(
    "automation_type, timing",
    [
        ("forecasting", {}),
        ("forecasting", {"duration": "PT12H"}),
        ("scheduling", {"start-offset": "1D,DB"}),
        ("scheduling", {"end-offset": "2D,DB", "duration": "P1D"}),
        ("reporting", {}),
        ("reporting", {"end-offset": "DB"}),
        ("reporting", {"start-offset": "-1D,DB"}),
    ],
)
def test_a_window_the_runs_can_resolve_is_accepted(automation_type, timing):
    validate_automation_window(timing, automation_type)


@pytest.mark.parametrize("automation_type", ["forecasting", "scheduling"])
def test_offsets_that_end_before_they_start_are_refused(app, automation_type):
    with pytest.raises(ValidationError, match="does not end after it starts"):
        resolve_automation_window(
            {"start-offset": "1D,DB", "end-offset": "DB"},
            automation_type,
            TIMEZONE,
            SCHEDULED_AT,
        )


def test_report_offsets_that_end_before_they_start_are_refused(app):
    with pytest.raises(ValidationError, match="does not end after it starts"):
        prepare_report_parameters(
            {"start-offset": "DB", "end-offset": "-1D,DB"},
            "0 12 * * *",
            TIMEZONE,
            scheduled_at=SCHEDULED_AT,
        )


@pytest.mark.parametrize("automation_type", ["forecasting", "scheduling"])
def test_an_end_offset_stored_without_a_duration_is_named(app, automation_type):
    """Creating such an automation is refused, so resolving one says which field is missing, rather than raising a bare KeyError."""
    with pytest.raises(ValidationError, match="needs a 'start-offset' or a 'duration'"):
        resolve_automation_window(
            {"end-offset": "1D,DB"}, automation_type, TIMEZONE, SCHEDULED_AT
        )


@pytest.mark.parametrize(
    "scheduled_at, expected_start, expected_end",
    [
        # Yesterday's report is due at noon, and ends at midnight, so the previous cron fire time (yesterday noon) lies after its end.
        (
            SCHEDULED_AT,
            "2026-03-25T00:00:00+01:00",
            "2026-03-26T00:00:00+01:00",
        ),
        # Yesterday is the day the clocks went forward, which still starts at midnight, 23 hours before it ends.
        (
            datetime(2026, 3, 31, 10, 0, tzinfo=timezone.utc),
            "2026-03-29T00:00:00+01:00",
            "2026-03-30T00:00:00+02:00",
        ),
    ],
)
def test_a_first_report_with_an_end_offset_covers_the_cron_period_before_its_end(
    app, scheduled_at, expected_start, expected_end
):
    """Without a successful report to continue from, an "end-offset" alone covers one cron period, ending where the offset says."""
    message = prepare_report_parameters(
        {"end-offset": "-1D,DB"}, "0 12 * * *", TIMEZONE, scheduled_at=scheduled_at
    )
    assert pd.Timestamp(message["start"]) == pd.Timestamp(expected_start)
    assert pd.Timestamp(message["end"]) == pd.Timestamp(expected_end)


def test_a_report_does_not_reach_back_past_what_it_already_covered(app, caplog):
    """An "end-offset" alone starts where the last successful report ended, which a backward offset can leave behind.

    The window is then left empty, rather than ending before it starts.
    """
    automation_id = 4321
    key = f"automation-last-run:{automation_id}"
    app.redis_connection.set(key, "2026-03-27T00:00:00+01:00")
    try:
        with caplog.at_level("WARNING"):
            message = prepare_report_parameters(
                {"end-offset": "-1D,DB"},
                "0 12 * * *",
                TIMEZONE,
                automation_id=automation_id,
                scheduled_at=SCHEDULED_AT,
            )
    finally:
        app.redis_connection.delete(key)
    assert pd.Timestamp(message["start"]) == pd.Timestamp(message["end"])
    assert pd.Timestamp(message["end"]) == pd.Timestamp("2026-03-26T00:00:00+01:00")
    assert (
        "Nothing is reported until its window reaches past that moment." in caplog.text
    )


def test_a_calendar_duration_keeps_its_sub_second_part():
    """A duration with months or years is added field by field, so each field has to be carried over."""
    from flexmeasures.data.services.automations import _add_duration

    assert _add_duration(
        pd.Timestamp("2026-01-01T00:00:00+00:00"), "P1MT0.5S"
    ) == pd.Timestamp("2026-02-01T00:00:00.5+00:00")


@pytest.mark.parametrize("automation_type", ["forecasting", "scheduling"])
def test_offsets_spelled_before_pandas_3_keep_their_meaning(app, automation_type):
    """An automation stored under pandas 2 may spell an hour "H", which pandas 3 refuses, so it is read as "h"."""
    message = resolve_automation_window(
        {"start-offset": "HB,-3H", "end-offset": "HB,1H"},
        automation_type,
        TIMEZONE,
        SCHEDULED_AT,
    )
    assert message["start"] == "2026-03-27T09:00:00+01:00"
    if automation_type == "scheduling":
        assert message["duration"] == "PT4H"
    else:
        assert message["end"] == "2026-03-27T13:00:00+01:00"


def test_report_offsets_spelled_before_pandas_3_keep_their_meaning(app):
    """A report automation stored under pandas 2 with an hourly window, once failing for want of a window, as "-3H" and "1H" were skipped."""
    message = prepare_report_parameters(
        {"start-offset": "HB,-3H", "end-offset": "HB,1H"},
        "3 * * * *",
        TIMEZONE,
        scheduled_at=datetime(2026, 12, 14, 22, 3, tzinfo=timezone.utc),
    )
    assert message["start"] == "2026-12-14T20:00:00+01:00"
    assert message["end"] == "2026-12-15T00:00:00+01:00"


@pytest.mark.parametrize("field", ["start-offset", "end-offset"])
def test_an_offset_no_run_can_apply_is_refused(app, field):
    """A stored offset that is no Pandas offset is named, rather than skipped, which would silently move the window."""
    timing = {"start-offset": "-1D,DB", "end-offset": "DB"}
    timing[field] = "DB,-3X"
    with pytest.raises(ValidationError, match=f"Invalid {field}: '-3X'"):
        prepare_report_parameters(
            timing, "0 12 * * *", TIMEZONE, scheduled_at=SCHEDULED_AT
        )
    with pytest.raises(ValidationError, match=f"Invalid {field}: '-3X'"):
        resolve_automation_window(timing, "forecasting", TIMEZONE, SCHEDULED_AT)
