"""Nowcasting: correct the near term of a forecast with the latest measurements, right before a schedule is computed.

A schedule that reacts to a measured departure from its forecast gains little if it is recomputed on that same forecast.
The `PersistenceNowcaster` takes the level measured over the last few minutes,
holds it for a short while, and then fades it linearly into the forecast on record.
It works whatever produced that forecast (a forecasting automation, a forecast triggered by hand, or a client that posted it),
because it trains no model and reads no regressors.
In a small test on a household load, this took about a third off the error over the next half hour,
nearly as much as running the forecasting model again with the latest data.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import numpy as np
import pandas as pd
import timely_beliefs as tb
from timely_beliefs import NominalDuration
from marshmallow import Schema, ValidationError, fields, validates_schema

from flexmeasures.data.models.data_sources import DataGenerator, DataSource
from flexmeasures.data.models.time_series import (
    Sensor,
    TimedBelief,
    _select_latest_version_and_belief_per_event,
)
from flexmeasures.data.queries.utils import simplify_index
from flexmeasures.data.schemas.sensors import InflexibleDeviceSchema, SensorReference
from flexmeasures.data.schemas.times import AwareDateTimeField, DurationField
from flexmeasures.utils.time_utils import server_now


class PersistenceNowcasterConfigSchema(Schema):
    """How far back the nowcaster looks, and how long the measured level holds and fades into the forecast.

    Durations count from the moment of the nowcast (the belief time of the schedule).
    """

    measurement_window = DurationField(
        data_key="measurement-window",
        load_default=timedelta(minutes=15),
        metadata=dict(
            description="The measured level is the mean of the measurements of events ending within this window before the nowcast."
        ),
    )
    hold = DurationField(
        load_default=timedelta(minutes=15),
        metadata=dict(description="How long the measured level holds unchanged."),
    )
    fade_until = DurationField(
        data_key="fade-until",
        load_default=timedelta(minutes=60),
        metadata=dict(
            description="When the measured level has faded (linearly, after the hold) into the forecast on record."
        ),
    )
    horizon = DurationField(
        load_default=timedelta(hours=2),
        metadata=dict(
            description="How far ahead to nowcast; beyond the fade, only where the forecast on record has no value, which the measured level then fills in."
        ),
    )

    @validates_schema
    def validate_durations(self, data: dict, **kwargs):
        """Require plain durations, a fade that ends after the hold, and a horizon that reaches at least to the end of the fade."""
        durations = {
            key: data[key]
            for key in ("measurement_window", "hold", "fade_until", "horizon")
        }
        for key, duration in durations.items():
            if not isinstance(duration, timedelta) or duration <= timedelta(0):
                raise ValidationError(
                    "Must be a positive duration in hours or minutes.", key
                )
        if durations["fade_until"] <= durations["hold"]:
            raise ValidationError("Must be longer than the hold.", "fade_until")
        if durations["horizon"] < durations["fade_until"]:
            raise ValidationError("Must not end before the fade does.", "horizon")


def measured_level_weights(
    event_starts: pd.DatetimeIndex,
    resolution: timedelta,
    prior: datetime,
    hold: timedelta,
    fade_until: timedelta,
) -> np.ndarray:
    """The weight of the measured level for each event, averaged over the event's duration.

    The weight is 1 until `hold` after `prior`, then falls linearly to 0 at `fade_until` after `prior`, and stays 0 from there.
    Averaging over the event, rather than taking the weight at its start, makes the blend the same whatever the sensor's resolution.

    :param event_starts:    Starts of the events.
    :param resolution:      Duration of each event.
    :param prior:           The moment of the nowcast, from which the hold and fade count.
    :param hold:            How long the weight stays 1.
    :param fade_until:      When the weight reaches 0, which must be after the hold.
    :returns:               One weight per event, between 0 and 1.
    """
    knots = np.array([hold.total_seconds(), fade_until.total_seconds()])

    def weight(seconds: np.ndarray) -> np.ndarray:
        return np.interp(seconds, knots, [1.0, 0.0])

    weights = []
    for event_start in event_starts:
        a = (event_start - prior).total_seconds()
        b = a + resolution.total_seconds()
        # The weight is linear between its knots, so the trapezoid rule over the knots inside the event is exact.
        points = np.array([a, *[k for k in knots if a < k < b], b])
        values = weight(points)
        area = np.sum((values[1:] + values[:-1]) / 2 * np.diff(points))
        weights.append(area / (b - a))
    return np.array(weights)


def blend_nowcast(
    measured_level: float,
    base: pd.Series,
    resolution: timedelta,
    prior: datetime,
    hold: timedelta,
    fade_until: timedelta,
) -> tuple[pd.Series, np.ndarray]:
    """Blend a measured level into a forecast: hold it, then fade it linearly into the forecast.

    Where the forecast has no value, the measured level is kept (persistence).

    :param measured_level:  The level measured right before `prior`.
    :param base:            The forecast to blend into, indexed by event start, with NaN where it has no value.
    :param resolution:      Duration of each event.
    :param prior:           The moment of the nowcast, from which the hold and fade count.
    :param hold:            How long the measured level holds unchanged.
    :param fade_until:      When the measured level has faded into the forecast.
    :returns:               The nowcast, on the index of `base`, and the weight the measured level got for each event.

    Example::

        >>> index = pd.date_range("2026-01-01T10:00+01:00", periods=6, freq="15min")
        >>> nowcast, _ = blend_nowcast(
        ...     4.0, pd.Series([1.0, 1, 1, 1, None, 1], index=index), timedelta(minutes=15),
        ...     index[0].to_pydatetime(), timedelta(minutes=15), timedelta(minutes=60),
        ... )
        >>> [round(value, 3) for value in nowcast]
        [4.0, 3.5, 2.5, 1.5, 4.0, 1.0]
    """
    weights = measured_level_weights(base.index, resolution, prior, hold, fade_until)
    values = weights * measured_level + (1 - weights) * base
    return values.where(base.notna(), measured_level), weights


def is_nowcast_source(source: DataSource) -> bool:
    """Tell whether a data source is a nowcaster's, whose beliefs a nowcast should not build on."""
    return (
        source.type == PersistenceNowcaster.__data_generator_base__
        and source.model == PersistenceNowcaster.__name__
    )


def search_beliefs_without_nowcasts(
    sensor: Sensor,
    preferred_sources: list[DataSource] | None = None,
    **search_kwargs,
) -> tb.BeliefsDataFrame:
    """Search one deterministic belief per event, as `TimedBelief.search` would, but leaving out the beliefs of nowcasters.

    :param sensor:              The sensor to search.
    :param preferred_sources:   Sources to search only, in the order of preference, as `TimedBelief.search` takes them.
    :param search_kwargs:       Further filters for `TimedBelief.search`.
    """
    bdf = TimedBelief.search(
        sensor,
        source=preferred_sources,
        most_recent_beliefs_only=True,
        one_deterministic_belief_per_event_per_source=True,
        **search_kwargs,
    )
    if bdf.empty:
        return bdf
    keep = [
        not is_nowcast_source(source) for source in bdf.index.get_level_values("source")
    ]
    return _select_latest_version_and_belief_per_event(
        bdf[keep], preferred_sources=preferred_sources
    )


def _source_filters(reference: Sensor | SensorReference) -> dict:
    """The source filters of a sensor reference, as `TimedBelief.search` takes them."""
    if not isinstance(reference, SensorReference):
        return {}
    return dict(
        source_types=reference.source_types,
        exclude_source_types=reference.exclude_source_types,
        source_account_ids=(
            [account.id for account in reference.source_account]
            if reference.source_account
            else None
        ),
    )


def _clean(reference: Sensor | SensorReference, values: pd.Series) -> pd.Series:
    """Apply the bounds of a sensor reference, if it has any, as the scheduler does to what it reads."""
    if isinstance(reference, SensorReference) and reference.has_bounds:
        return pd.Series(reference.apply_bounds(values.to_numpy()), index=values.index)
    return values


class PersistenceNowcasterParametersSchema(Schema):
    """Which sensors to nowcast, for a schedule starting when, as known when."""

    sensors = fields.List(
        fields.Nested(InflexibleDeviceSchema),
        required=True,
        metadata=dict(
            description="The sensors to nowcast, each as a scheduler reads it (with its source filters and bounds)."
        ),
    )
    start = AwareDateTimeField(
        required=True,
        metadata=dict(description="Start of the schedule the nowcast is for."),
    )
    prior = AwareDateTimeField(
        load_default=None,
        metadata=dict(
            description="The moment of the nowcast, which is its belief time (by default, now)."
        ),
    )


class PersistenceNowcaster(DataGenerator):
    """Hold the level measured right before a schedule, and fade it into the forecast on record.

    Its data source is of type "forecaster", so a forecaster's training, which leaves out forecasts, leaves out nowcasts, too.
    Its config (see `PersistenceNowcasterConfigSchema`) is recorded on its data source.
    It is not offered as a forecaster to pick by name, as it only serves schedules that react (see `queue_nowcast_job`).

    Computing returns one result per sensor with a nowcast, and leaves the reason for any other sensor in `report`.
    """

    __data_generator_base__ = "forecaster"
    _config_schema = PersistenceNowcasterConfigSchema()
    _parameters_schema = PersistenceNowcasterParametersSchema()

    #: What the last computation did per sensor: a nowcast, or why not.
    report: list[dict[str, Any]]

    def __init__(self, config: dict | None = None, save_config: bool = True):
        """Set up a nowcaster with a serialized config (by default, the defaults of its schema)."""
        super().__init__(config=config or {}, save_config=save_config)
        self.report = []

    @property
    def input_sensors(self) -> list:
        """The sensors whose measurements and forecasts the nowcasts are made from."""
        return self._resolve_sensors((self._parameters or {}).get("sensors"))

    @property
    def output_sensors(self) -> list:
        """The sensors the nowcasts are recorded on, whose organisation the data source belongs to."""
        return self.input_sensors

    def _compute(
        self,
        sensors: list[Sensor | SensorReference],
        start: datetime,
        prior: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Nowcast each sensor, and say in `report` what was done for each of them.

        :param sensors: The sensors, each as a scheduler reads it.
        :param start:   Start of the schedule.
        :param prior:   The moment of the nowcast (by default, now).
        :returns:       Per sensor with a nowcast, its sensor and data, to be saved even where it repeats the last nowcast,
                        so that it is the most recent belief as of `prior`.
        """
        if prior is None:
            prior = server_now()
        results = []
        self.report = []
        for reference in sensors:
            sensor = (
                reference.sensor
                if isinstance(reference, SensorReference)
                else reference
            )
            entry: dict[str, Any] = {"sensor": sensor.id}
            self.report.append(entry)
            bdf, entry["message"] = self._nowcast(reference, start=start, prior=prior)
            if bdf is None:
                entry["status"] = "skipped"
                continue
            entry["status"] = "recorded"
            entry["source"] = self.data_source.id
            entry["until"] = bdf.event_ends.max().isoformat()
            results.append(
                {
                    "sensor": sensor,
                    "data": bdf,
                    "save_even_if_unchanged": bdf.index.get_level_values(
                        "event_start"
                    ).unique(),
                }
            )
        return results

    def _nowcast(
        self,
        reference: Sensor | SensorReference,
        start: datetime,
        prior: datetime,
    ) -> tuple[tb.BeliefsDataFrame | None, str]:
        """Compute a nowcast from the measurements before `prior` and the forecast a schedule would read.

        The measured level is the mean of the measurements (beliefs formed at or after their event ended) of events ending within the measurement window before `prior`.
        The forecast is what a scheduler reads through the reference (with its source filters), as known at `prior`, without nowcasts.
        The nowcast covers the events from the one in progress at `prior` (or at `start`, if later) up to the horizon,
        but leaves out the events where it would repeat the forecast exactly (after the fade, where the forecast has a value).

        :param reference:   The sensor, or the sensor reference (with source filters and bounds) through which a scheduler reads it.
        :param start:       Start of the schedule.
        :param prior:       The moment of the nowcast: the belief time of the schedule.
        :returns:           The nowcast, believed at `prior`, and a description of it;
                            or None, and the reason why there is no nowcast.
        """
        sensor = (
            reference.sensor if isinstance(reference, SensorReference) else reference
        )
        resolution = sensor.event_resolution
        if resolution == timedelta(0):
            return (
                None,
                "This sensor records instantaneous events, which cannot be nowcast at a resolution.",
            )
        if isinstance(resolution, NominalDuration):
            return (
                None,
                "This sensor records values per calendar day, month or year, which cannot be nowcast.",
            )
        prior = prior.astimezone(timezone.utc)
        start = start.astimezone(timezone.utc)
        config = self._config

        # The level measured right before the schedule, by whichever source, not only the ones the reference selects (which may be forecasters only).
        window = config["measurement_window"]
        measurements = search_beliefs_without_nowcasts(
            sensor,
            events_occurring_after=prior - window,
            events_occurring_before=prior,
            beliefs_before=prior,
            horizons_at_most=timedelta(0),
        )
        if not measurements.empty:
            event_ends = measurements.event_ends
            measurements = measurements[
                (event_ends > prior - window) & (event_ends <= prior)
            ]
        measured = _clean(reference, simplify_index(measurements)["event_value"])
        measured = measured.dropna()
        if measured.empty:
            return (
                None,
                f"No measurements of events ending within {_describe(window)} before {prior.isoformat()}.",
            )
        measured_level = float(measured.mean())

        # The forecast a schedule would read for these events, without nowcasts.
        horizon_end = prior + config["horizon"]
        index = pd.date_range(
            _floor(max(start, prior), resolution),
            _ceil(horizon_end, resolution),
            freq=resolution,
            inclusive="left",
        )
        if index.empty:
            return (
                None,
                f"The schedule starts more than {_describe(config['horizon'])} after {prior.isoformat()}, beyond the nowcast horizon.",
            )
        base_bdf = search_beliefs_without_nowcasts(
            sensor,
            preferred_sources=(
                reference.sources if isinstance(reference, SensorReference) else None
            ),
            events_occurring_after=index[0],
            events_occurring_before=index[-1] + resolution,
            beliefs_before=prior,
            **_source_filters(reference),
        )
        base = simplify_index(base_bdf)["event_value"]
        base.index = base.index.tz_convert(timezone.utc)
        base = _clean(reference, base.reindex(index))

        values, weights = blend_nowcast(
            measured_level,
            base,
            resolution,
            prior,
            config["hold"],
            config["fade_until"],
        )
        values = values[(weights > 0) | base.isna()]
        bdf = tb.BeliefsDataFrame(
            pd.DataFrame(
                {
                    "event_start": values.index,
                    "belief_time": prior,
                    "event_value": values.to_numpy(),
                }
            ),
            source=self.data_source,
            sensor=sensor,
        )
        return (
            bdf,
            f"Held the level of {measured_level:g} {sensor.unit} measured over the last {_describe(window)},"
            f" fading into the forecast on record by {_describe(config['fade_until'])} after {prior.isoformat()}.",
        )


def _describe(duration: timedelta) -> str:
    """Say a duration in minutes."""
    return f"{duration.total_seconds() / 60:g} minutes"


def _floor(dt: datetime, resolution: timedelta) -> datetime:
    """Floor a timezone-aware datetime to a multiple of the resolution, counted from the epoch."""
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    return dt - (dt - epoch) % resolution


def _ceil(dt: datetime, resolution: timedelta) -> datetime:
    """Ceil a timezone-aware datetime to a multiple of the resolution, counted from the epoch."""
    floored = _floor(dt, resolution)
    return floored if floored == dt else floored + resolution
