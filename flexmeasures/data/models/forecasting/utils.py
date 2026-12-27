from __future__ import annotations

from typing import Literal

import numpy as np
import pandas as pd
import timely_beliefs as tb
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.schemas.attributes import get_cell_method
from flexmeasures.data.schemas.sensors import SensorReference

from datetime import datetime, timedelta

from flexmeasures.data import db
from flexmeasures.utils.bound_utils import apply_bounds_to_values, parse_bounds


def negative_to_zero(x: np.ndarray) -> np.ndarray:
    return np.where(x < 0, 0, x)


def apply_forecast_post_processing(
    data: pd.DataFrame,
    horizon: int,
    config: dict,
    sensor_unit: str,
) -> pd.DataFrame:
    """Apply configured clipping and snapping to forecast horizon columns.

    Snapping runs first, on the unmodified predictions, so intervals cannot cascade.
    Clipping to ``lower``/``upper`` runs afterwards and always takes precedence, so a
    snap target outside the bounds is still clipped back into range.

    :param data:        DataFrame containing one column per forecast horizon.
    :param horizon:     Maximum forecast horizon in time-steps.
    :param config:      Forecaster config with optional ``lower``, ``upper`` and ``snap`` fields.
    :param sensor_unit: Unit of the sensor to which forecasts will be saved.
    :returns:           A DataFrame with post-processed forecast values.
    """
    lower = config.get("lower")
    upper = config.get("upper")
    snap = config.get("snap") or {}

    if lower is None and upper is None and not snap:
        return data

    processed = data.copy()
    forecast_columns = [f"{h}h" for h in range(1, horizon + 1)]
    lower_value, upper_value, snap_intervals = parse_bounds(
        lower, upper, snap, sensor_unit
    )

    for column in forecast_columns:
        processed[column] = apply_bounds_to_values(
            processed[column].to_numpy(dtype=float),
            lower_value,
            upper_value,
            snap_intervals,
        )
    return processed


def data_to_bdf(
    data: pd.DataFrame,
    horizon: int,
    probabilistic: bool,
    target_sensor: Sensor | SensorReference,
    sensor_to_save: Sensor,
    data_source: DataSource,
    refresh_source: bool = True,
) -> tb.BeliefsDataFrame:
    """
    Converts a prediction DataFrame into a BeliefsDataFrame for saving to the database.

    :param data:            DataFrame containing predictions for different forecast horizons.
                            If probabilistic forecasts are generated, `data` includes a `component` column,
                            which encodes which quantile (cumulative probability) the row corresponds to.
    :param horizon:         Maximum forecast horizon in time-steps relative to the sensor's resolution.
                            For example, if the sensor resolution is 1 hour, a horizon of 48 represents
                            a forecast horizon of 48 hours. Similarly, if the sensor resolution is 15 minutes,
                            a horizon of 4*48 represents a forecast horizon of 48 hours.
    :param probabilistic:   Whether the forecasts are probabilistic or deterministic.
    :param target_sensor:   The Sensor object for which the predictions are made, or a source-filtered reference to it.
    :param sensor_to_save:  The Sensor object to save the forecasts to.
    :param data_source:     The DataSource object to attribute the forecasts to.
    :param refresh_source:  Resolve the source in the database for legacy callers. Disable for computation without writes.
    :returns:               A formatted BeliefsDataFrame ready for database insertion.
    """
    df = data.reset_index()

    # Rename target to '0h'
    df = df.rename(columns={f"{target_sensor.name} (ID: {target_sensor.id})": "0h"})
    df["event_start"] = pd.to_datetime(df["event_start"])
    df["belief_time"] = pd.to_datetime(df["belief_time"])

    # Probabilities
    probabilistic_values = (
        [float(x.rsplit("_", 1)[-1]) for x in data.index.get_level_values("component")]
        if probabilistic
        else [0.5] * len(df)
    )

    # Build horizons
    horizons = pd.Series(range(1, horizon + 1), name="h")
    expanded = pd.concat([df.assign(h=h) for h in horizons], ignore_index=True)

    # Add shifted event_starts
    expanded["event_start"] = expanded["event_start"] + expanded["h"].apply(
        lambda h: target_sensor.event_resolution * h
    )

    # Forecast values
    expanded["forecasts"] = expanded.apply(lambda r: r[f"{r.h}h"], axis=1)

    # Probabilities (repeat original values across horizons)
    expanded["cumulative_probability"] = np.repeat(probabilistic_values, horizon)

    # Cleanup
    test_df = expanded[
        ["event_start", "belief_time", "forecasts", "cumulative_probability"]
    ].copy()
    test_df["event_start"] = (
        test_df["event_start"]
        .dt.tz_localize("UTC")
        .dt.tz_convert(target_sensor.timezone)
    )
    test_df["belief_time"] = (
        test_df["belief_time"]
        .dt.tz_localize("UTC")
        .dt.tz_convert(target_sensor.timezone)
    )

    # Build forecast DataFrame
    forecast_df = pd.DataFrame(
        {
            "forecasts": test_df["forecasts"].values,
            "cumulative_probability": test_df["cumulative_probability"].values,
        },
        index=pd.MultiIndex.from_arrays(
            [test_df["event_start"], test_df["belief_time"]],
            names=["event_start", "belief_time"],
        ),
    )

    # # Set up forecaster regressors attributes to be saved on the datasource
    # # use sensor names from the database and id's in attribute
    # # use sensor names from cli command for model name
    #
    # if "autoregressive" in regressors:
    #     regressors_names = "autoregressive"
    # else:
    #     regressors_names = ", ".join(regressors)
    #
    # data_source = get_or_create_source(
    #     source="forecaster",
    #     model=f"CustomLGBM ({regressors_names})",
    #     source_type="forecaster",
    #     attributes=self.data_source.attributes,
    # )
    source = refresh_data_source(data_source) if refresh_source else data_source

    # Convert to BeliefsDataFrame
    bdf = tb.BeliefsDataFrame(
        forecast_df.reset_index().rename(columns={"forecasts": "event_value"}),
        source=source,
        sensor=sensor_to_save,
    )
    return bdf


def floor_to_resolution(dt: datetime, resolution: timedelta) -> datetime:
    delta_seconds = resolution.total_seconds()
    floored = dt.timestamp() - (dt.timestamp() % delta_seconds)
    return datetime.fromtimestamp(floored, tz=dt.tzinfo)


def refresh_data_source(data_source: DataSource) -> DataSource:
    """Refresh the potentially detached data source.

    This avoids a sqlalchemy.exc.IntegrityError / psycopg2.errors.ForeignKeyViolation
    for the data source ID not being present in the data_source table.

    Prefer looking up by ID when available: this sidesteps the ``attributes_hash``
    mismatch that arises because PostgreSQL JSONB returns keys in alphabetical order,
    while the stored hash was originally computed from the Python insertion-order dict.
    """

    if data_source.id is not None:
        refreshed = db.session.get(DataSource, data_source.id)
        if refreshed is not None:
            return refreshed

    from flexmeasures.data.services.data_sources import get_or_create_source

    return get_or_create_source(
        data_source.name,
        source_type=data_source.type,
        model=data_source.model,
        version=data_source.version,
        attributes=data_source.attributes,
        # The organisation is part of what identifies a source, so a detached one has to carry its own along.
        # Looking up without it asks for a source belonging to none, which would make a second source beside the organisation's.
        account=data_source.account,
    )


def get_upsampling_method(
    sensor_or_reference: Sensor | SensorReference,
) -> Literal["hold", "line", "curve"]:
    """Tell how to spread a regressor's readings over the rows of a target with a finer resolution.

    Readings hold for the time they cover, unless the sensor's ``interpolate`` attribute says how its signal moves between readings.
    What to do then depends on what each reading stands for, as told by the sensor's ``cell-method`` attribute:

    - ``interpolate: monotone`` smooths averages (``cell-method: mean``, the default) with a curve that preserves them;
    - ``interpolate: linear`` draws straight lines between instants (``cell-method: point``).

    Any other combination holds each reading.

    :param sensor_or_reference: The regressor, whose attributes are those of its sensor.
    :returns:                   "hold", "line" or "curve".
    :raises ValidationError:    If the sensor asks for interpolation, and its ``cell-method`` is unknown.
    """
    sensor = (
        sensor_or_reference.sensor
        if isinstance(sensor_or_reference, SensorReference)
        else sensor_or_reference
    )
    get_attribute = getattr(sensor, "get_attribute", None)
    interpolate = get_attribute("interpolate") if get_attribute is not None else None
    if interpolate is None:
        return "hold"
    cell_method = get_cell_method(sensor) or "mean"
    if (interpolate, cell_method) == ("monotone", "mean"):
        return "curve"
    if (interpolate, cell_method) == ("linear", "point"):
        return "line"
    return "hold"


def smooth_averages(values: np.ndarray, rows_per_reading: int) -> np.ndarray:
    """Spread averages over the rows they cover, along a curve that preserves each average.

    Each reading becomes a parabola, which meets those of adjacent readings halfway between their averages.
    Next to a missing reading, or at either end, it ends at its own average.
    A parabola is flattened where it would leave the range of the readings,
    so irradiance does not become negative and cloud cover does not exceed 100%.
    Only adjacent readings (and the range of all readings) affect the result, and rows that no reading covers stay empty.

    :param values:              Each reading at the first row it covers, and NaN in all other rows.
    :param rows_per_reading:    Number of rows a reading covers, although the next reading may come sooner,
                                as for a daily reading on a day of 23 hours.
    :returns:                   The value of each row, which is the average of the curve over that row.

    Example::

        >>> nan = np.nan
        >>> smooth_averages(np.array([0, nan, 3, nan, 6, nan]), 2)
        array([0.  , 0.  , 2.25, 3.75, 6.  , 6.  ])
    """
    starts = np.flatnonzero(~np.isnan(values))
    smoothed = np.full(len(values), np.nan)
    if len(starts) == 0:
        return smoothed
    averages = values[starts]
    ends = starts + rows_per_reading
    ends[:-1] = np.minimum(ends[:-1], starts[1:])
    rows_per_window = np.minimum(ends, len(values)) - starts
    # The first reading may have started before the first row, in which case only its last part is in view.
    curve_starts = starts.copy()
    if len(starts) > 1 and ends[0] == starts[1]:
        curve_starts[0] = ends[0] - rows_per_reading

    # Where each parabola starts and ends
    is_adjacent = ends[:-1] == starts[1:]
    halfway = (averages[:-1] + averages[1:]) / 2
    left, right = averages.copy(), averages.copy()
    left[1:] = np.where(is_adjacent, halfway, left[1:])
    right[:-1] = np.where(is_adjacent, halfway, right[:-1])

    # The parabola left + linear * x + quadratic * x**2, for x from 0 to 1, has the reading as its average.
    quadratic = 3 * (left + right) - 6 * averages
    linear = right - left - quadratic
    reading = np.repeat(np.arange(len(starts)), rows_per_window)
    rows = np.flatnonzero(
        pd.Series(values).ffill(limit=rows_per_reading - 1).notna().to_numpy()
    )
    length = (ends - curve_starts)[reading]
    x0 = (rows - curve_starts[reading]) / length
    x1 = x0 + 1 / length
    deviations = (
        (left - averages)[reading]
        + linear[reading] * (x0 + x1) / 2
        + quadratic[reading] * (x0**2 + x0 * x1 + x1**2) / 3
    )

    # Scale down the deviations of a reading that would leave the range of the readings, which preserves its average.
    first_rows = np.cumsum(rows_per_window) - rows_per_window
    highest = np.maximum.reduceat(deviations, first_rows)
    lowest = np.minimum.reduceat(deviations, first_rows)
    scale = np.ones(len(starts))
    too_high = averages + highest > averages.max()
    scale[too_high] = ((averages.max() - averages) / np.where(too_high, highest, 1))[
        too_high
    ]
    too_low = averages + lowest < averages.min()
    scale[too_low] = np.minimum(
        scale, (averages.min() - averages) / np.where(too_low, lowest, 1)
    )[too_low]
    smoothed[rows] = averages[reading] + scale[reading] * deviations
    return smoothed
