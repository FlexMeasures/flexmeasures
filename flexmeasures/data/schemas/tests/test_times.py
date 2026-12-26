import re
from datetime import datetime, timedelta

import click
import pytest
import pytz
import isodate
from timely_beliefs import NominalDuration
from marshmallow import ValidationError

from flexmeasures.data.schemas.times import (
    DurationField,
    DurationValidationError,
    EventResolutionField,
    ResolutionField,
    TimezoneField,
)


@pytest.mark.parametrize(
    "duration_input, exp_deserialization",
    [
        ("PT1H", timedelta(hours=1)),
        ("PT6M", timedelta(minutes=6)),
        ("PT6H", timedelta(hours=6)),
        ("P2DT1H", timedelta(hours=49)),  # https://github.com/gweis/isodate/issues/74
    ],
)
def test_duration_field_straightforward(duration_input, exp_deserialization):
    """Testing straightforward cases"""
    df = DurationField()
    deser = df.deserialize(duration_input, None, None)
    assert deser == exp_deserialization
    assert df.serialize("duration", {"duration": deser}) == duration_input


@pytest.mark.parametrize(
    "duration_input, exp_deserialization, grounded_timedelta",
    [
        ("P1M", isodate.Duration(months=1), timedelta(days=29)),
        ("PT24H", isodate.Duration(hours=24), timedelta(hours=24)),
        ("P2D", isodate.Duration(hours=48), timedelta(hours=48)),
        # following are calendar periods including a transition to daylight saving time (DST)
        ("P2M", isodate.Duration(months=2), timedelta(days=60) - timedelta(hours=1)),
        # ("P8W", isodate.Duration(days=7*8), timedelta(weeks=8) - timedelta(hours=1)),
        # ("P100D", isodate.Duration(days=100), timedelta(days=100) - timedelta(hours=1)),
        # following is a calendar period with transitions to DST and back again
        ("P1Y", isodate.Duration(years=1), timedelta(days=366)),
    ],
)
def test_duration_field_nominal_grounded(
    duration_input, exp_deserialization, grounded_timedelta
):
    """Nominal durations are tricky:
    https://en.wikipedia.org/wiki/Talk:ISO_8601/Archive_2#Definition_of_Duration_is_incorrect
    We want to test if we can ground them as expected.
    We use a particular datetime to ground, in a leap year February.
    For the Europe/Amsterdam timezone, daylight saving time started on March 29th 2020.
    # todo: the commented out tests pass as soon as we parse with isodate.parse_duration(..., as_timedelta_if_possible=False), which stops it coercing ISO 8601 days into datetime.timedelta days.
    # That option landed in https://github.com/gweis/isodate/pull/64, after this todo was written, but adopting it needs each caller to ground its duration first.
    """
    df = DurationField()
    deser = df.deserialize(duration_input, None, None)
    assert deser == exp_deserialization
    dummy_time = pytz.timezone("Europe/Amsterdam").localize(
        datetime(2020, 2, 22, 18, 7)
    )
    grounded = DurationField.ground_from(deser, dummy_time)
    assert grounded == grounded_timedelta


@pytest.mark.parametrize(
    "duration_input, error_msg",
    [
        ("", "Unable to parse duration string"),
        ("1H", "Unable to parse duration string"),
        ("PP1M", "time designator 'T' missing"),
        ("PT2D", "Unrecognised ISO 8601 date format"),
        ("PT40S", "FlexMeasures only support multiples of 1 minute."),
    ],
)
def test_duration_field_invalid(duration_input, error_msg):
    df = DurationField()
    with pytest.raises(DurationValidationError) as ve:
        df.deserialize(duration_input, None, None)
    assert error_msg in str(ve)


@pytest.mark.parametrize(
    "resolution_input, exp_deserialization",
    [
        ("PT15M", timedelta(minutes=15)),
        ("PT1H", timedelta(hours=1)),
        ("PT24H", timedelta(hours=24)),
        ("PT1.5H", timedelta(minutes=90)),
        # calendar units depend on the date, so they are kept apart from time
        ("P1D", NominalDuration(days=1)),
        ("P1W", NominalDuration(days=7)),
        ("P1M", NominalDuration(months=1)),
        ("P1Y", NominalDuration(months=12)),
        ("P3M", NominalDuration(months=3)),
    ],
)
def test_resolution_field_positive(resolution_input, exp_deserialization):
    """A resolution spanning a positive amount of time deserializes, telling calendar units from time."""
    rf = ResolutionField()
    assert rf.deserialize(resolution_input, None, None) == exp_deserialization


@pytest.mark.parametrize(
    "resolution_input",
    [
        "PT0S",
        "PT0M",
        "P0D",
        "-PT15M",
        "-P1D",
        "-P1M",
    ],
)
def test_resolution_field_not_positive(resolution_input):
    """A resolution that does not span a positive amount of time is rejected.

    Without this validation, a zero resolution would crash the API with a ZeroDivisionError,
    and a negative resolution would silently describe an empty set of events.
    """
    rf = ResolutionField()
    with pytest.raises(DurationValidationError) as ve:
        rf.deserialize(resolution_input, None, None)
    assert "FlexMeasures only supports a positive resolution" in str(ve)


@pytest.mark.parametrize("text", ["PT15M", "PT24H", "P1D", "P7D", "P1M", "P1Y", "P0D"])
def test_event_resolution_field_writes_what_it_read(text):
    """Notably, P1D and PT24H do not turn into one another."""
    field = EventResolutionField()
    assert field._serialize(field.deserialize(text), None, None) == text


@pytest.mark.parametrize(
    "text", ["P1DT12H", "P1MT1H", "P0.5D", "P1.5M", "P2M", "P6M", "P1M1D", "P1Y6M"]
)
def test_event_resolution_field_refuses_what_sensors_cannot_have(text):
    with pytest.raises(DurationValidationError, match="only supports a resolution"):
        EventResolutionField().deserialize(text)


def test_resolution_field_still_validates_duration():
    """A resolution is still subject to the validation that any duration is subject to."""
    rf = ResolutionField()
    with pytest.raises(DurationValidationError) as ve:
        rf.deserialize("PT40S", None, None)
    assert "FlexMeasures only support multiples of 1 minute." in str(ve)


@pytest.mark.parametrize("timezone", ("UTC", "Europe/Amsterdam", "Etc/GMT+1"))
def test_timezone_field_accepts_iana_names(timezone):
    assert TimezoneField().deserialize(timezone) == timezone


@pytest.mark.parametrize(
    "timezone",
    (
        "Europe/NotAmsterdam",
        # Only the exact IANA name counts, so neither a padded name ...
        " Europe/Amsterdam",
        # ... nor a UTC offset or an abbreviation, which are no IANA names.
        "+02:00",
        "CEST",
        "",
    ),
)
def test_timezone_field_rejects_anything_but_an_exact_iana_name(timezone):
    with pytest.raises(ValidationError, match="does not exist") as exc_info:
        TimezoneField().deserialize(timezone)
    assert "Did you mean" not in str(exc_info.value)


@pytest.mark.parametrize(
    "timezone, exact_name",
    [
        ("utc", "UTC"),
        ("europe/amsterdam", "Europe/Amsterdam"),
        ("EUROPE/AMSTERDAM", "Europe/Amsterdam"),
    ],
)
def test_timezone_field_suggests_the_exact_name_for_a_name_in_the_wrong_case(
    timezone, exact_name
):
    """pandas, pytz and zoneinfo accept such a name, so the field names the exact one it expects instead."""
    with pytest.raises(
        ValidationError,
        match=re.escape(
            f"Timezone '{timezone}' does not exist. Did you mean '{exact_name}'?"
        ),
    ):
        TimezoneField().deserialize(timezone)


def test_timezone_field_works_as_a_click_option_type():
    """Click calls the field with the option's value, which gives the name back, or a usage error (rather than a traceback) for a bad name."""
    assert TimezoneField()("Asia/Tokyo") == "Asia/Tokyo"
    with pytest.raises(
        click.BadParameter, match="Timezone 'Asia/Tokio' does not exist"
    ):
        TimezoneField()("Asia/Tokio")
