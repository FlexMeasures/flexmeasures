from __future__ import annotations

import json
from datetime import datetime, timedelta

from flask import current_app
from marshmallow import fields, Schema, validates_schema
from marshmallow.exceptions import ValidationError
import isodate
from isodate.isoerror import ISO8601Error
from pytz import all_timezones_set
import pandas as pd

from flexmeasures.data.schemas.utils import FMValidationError, MarshmallowClickMixin
from flexmeasures.utils.time_utils import as_user_time


class DurationValidationError(FMValidationError):
    status = "INVALID_PERIOD"  # USEF error status


class DurationField(MarshmallowClickMixin, fields.Str):
    """Field that deserializes to a ISO8601 Duration
    and serializes back to a string."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # Define the string format for OpenAPI
        # The duration notation as defined by [RFC 3339, appendix A](https://tools.ietf.org/html/rfc3339#appendix-A), for example, PT24H
        if not self.metadata:
            self.metadata = {}
        self.metadata["format"] = "duration"

    def _deserialize(self, value, attr, data, **kwargs) -> timedelta | isodate.Duration:
        """
        Use the isodate library to turn an ISO8601 string into a timedelta.
        For some non-obvious cases, it will become an isodate.Duration, see
        ground_from for more.
        This method throws a ValidationError if the string is not ISO norm.
        """
        try:
            duration_value = isodate.parse_duration(value)
        except (ISO8601Error, OverflowError) as iso_err:
            raise DurationValidationError(
                f"Cannot parse {value} as ISO8601 duration: {iso_err}"
            )
        if duration_value.seconds % 60 != 0 or duration_value.microseconds != 0:
            raise DurationValidationError(
                "FlexMeasures only support multiples of 1 minute."
            )
        return duration_value

    def _serialize(self, value, attr, obj, **kwargs):
        """
        An implementation of _serialize.
        It is not guaranteed to return the same string as was input,
        if ground_from has been used!
        """
        return isodate.strftime(value, "P%P")

    @staticmethod
    def ground_from(
        duration: timedelta | isodate.Duration, start: datetime | None
    ) -> timedelta:
        """
        For some valid duration strings (such as "P1M", a month),
        converting to a datetime.timedelta is not possible (no obvious
        number of days). In this case, `_deserialize` returned an
        `isodate.Duration`. We can derive the timedelta by grounding to an
        actual time span, for which we require a timezone-aware start datetime.
        """
        if isinstance(duration, isodate.Duration) and start:
            years = duration.years
            months = duration.months
            days = duration.days
            seconds = duration.tdelta.seconds
            offset = pd.DateOffset(
                years=years, months=months, days=days, seconds=seconds
            )
            return (pd.Timestamp(start) + offset).to_pydatetime() - start
        return duration


class ResolutionField(DurationField):
    """Field that deserializes to an ISO8601 Duration to be used as a resolution.

    On top of what DurationField accepts, a resolution must span a positive amount of time.
    A zero resolution describes no event frequency at all,
    and a negative resolution describes events going back in time,
    neither of which can be turned into a series of events.
    """

    def _deserialize(self, value, attr, data, **kwargs) -> timedelta | isodate.Duration:
        duration_value = super()._deserialize(value, attr, data, **kwargs)
        if not _spans_positive_time(duration_value):
            raise DurationValidationError(
                f"FlexMeasures only supports a positive resolution, got: {value}."
            )
        return duration_value


def _spans_positive_time(duration: timedelta | isodate.Duration) -> bool:
    """Whether the given duration spans a positive amount of time.

    Nominal durations (such as "P1M") are not grounded to an actual time span here,
    because their sign does not depend on the time span they are grounded to.
    Only years and months sit outside an isodate.Duration's tdelta;
    its days and seconds are held by that tdelta, so checking it covers them both.
    """
    if isinstance(duration, isodate.Duration):
        return (
            duration.years > 0 or duration.months > 0 or duration.tdelta > timedelta(0)
        )
    return duration > timedelta(0)


class PlanningDurationField(DurationField):
    @classmethod
    def load_default(cls):
        """
        Use this with the load_default arg to __init__ if you want the default FlexMeasures planning horizon.
        """
        return current_app.config.get("FLEXMEASURES_PLANNING_HORIZON")


class AwareDateTimeField(MarshmallowClickMixin, fields.AwareDateTime):
    """Field that de-serializes to a timezone aware datetime
    and serializes back to a string."""

    def _deserialize(self, value: str, attr, data, **kwargs) -> datetime:
        """
        Work-around until this PR lands:
        https://github.com/marshmallow-code/marshmallow/pull/1787
        """
        value = value.replace(" ", "+")
        return super()._deserialize(value, attr, data, **kwargs)


class StoredUTCDateTimeField(AwareDateTimeField):
    """Like AwareDateTimeField, for a column that stores UTC time without a timezone.

    Serializes in the timezone of the user making the request (see as_user_time),
    so a naive value from such a column is not passed on as if it were local time.
    """

    def _serialize(self, value: datetime | None, attr, obj, **kwargs):
        return super()._serialize(as_user_time(value), attr, obj, **kwargs)


def validate_storable_belief_time(value: datetime):
    """Refuse a belief time that pandas cannot represent, so saving it would crash.

    Pandas timestamps span 1677-09-21 to 2262-04-11.
    Filtering on a later time is fine, so only use this where belief times are stored.
    """
    earliest = pd.Timestamp.min.tz_localize("UTC")
    latest = pd.Timestamp.max.tz_localize("UTC")
    if not earliest <= value <= latest:
        raise ValidationError(
            f"{value.isoformat()} lies outside the range of belief times that can be stored, from {earliest.date()} to {latest.date()}."
        )


class AwareDateTimeOrDateField(AwareDateTimeField):
    """Like AwareDateTimeField, but accepts naive dates, which are localized to the FLEXMEASURES_TIMEZONE.

    If inclusive=False (the default), converts dates to (midnight at) the start of the day.
    Otherwise, if inclusive=True, converts dates to (midnight at) the end of the day.
    """

    def __init__(self, inclusive: bool = False, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.inclusive = inclusive

    def _deserialize(self, value: str, attr, data, **kwargs) -> datetime:
        """Try deserializing a naive date (ISO 8601) before falling back to an aware datetime."""
        try:
            dt = datetime.strptime(value, "%Y-%m-%d")
            timezone = current_app.config.get("FLEXMEASURES_TIMEZONE")
            dt_aware = pd.Timestamp(dt).tz_localize(timezone)
            if self.inclusive:
                return dt_aware + pd.DateOffset(days=1)
            return dt_aware
        except ValueError:
            return super()._deserialize(value, attr, data, **kwargs)


class TimeIntervalSchema(Schema):
    start = AwareDateTimeField(required=True)
    duration = DurationField(required=True)


class TimeIntervalField(MarshmallowClickMixin, fields.Dict):
    """Field that de-serializes to a TimeInterval defined with start and duration."""

    def _deserialize(self, value: str, attr, data, **kwargs) -> dict:
        try:
            v = json.loads(value)
        except json.JSONDecodeError:
            raise ValidationError()

        return TimeIntervalSchema().load(v)


class StartEndTimeSchema(Schema):
    start_time = AwareDateTimeField(required=False)
    end_time = AwareDateTimeField(required=False)

    @validates_schema
    def validate(self, data, **kwargs):
        if not (data.get("start_time") or data.get("end_time")):
            return
        if not (data.get("start_time") and data.get("end_time")):
            raise ValidationError(
                "Both start_time and end_time must be provided together."
            )
        if data["start_time"] >= data["end_time"]:
            raise ValidationError("start_time must be before end_time.")


class TimezoneField(MarshmallowClickMixin, fields.Str):
    """Field that validates an exact IANA timezone name."""

    def _deserialize(self, value, attr, obj, **kwargs) -> str:
        value = super()._deserialize(value, attr, obj, **kwargs)
        if value not in all_timezones_set:
            # A name in the wrong case, such as "utc", is an easy mistake, so we name the right one.
            exact_names = {name.lower(): name for name in all_timezones_set}
            if value.lower() in exact_names:
                raise FMValidationError(
                    f"Timezone '{value}' does not exist. Did you mean '{exact_names[value.lower()]}'?"
                )
            raise FMValidationError(f"Timezone '{value}' does not exist.")
        return value
