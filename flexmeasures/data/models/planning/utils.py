from __future__ import annotations

from contextlib import contextmanager
import logging
import os
import sys

from datetime import date, datetime, timedelta, timezone
from typing import Iterator, Literal

from flask import current_app
import pandas as pd
import numpy as np
import timely_beliefs as tb

from flexmeasures.data.models.planning.exceptions import UnknownPricesException
from flexmeasures.data.models.time_series import Sensor, TimedBelief
from flexmeasures.data.models.planning import StockCommitment
from flexmeasures.data.queries.utils import simplify_index
from flexmeasures.data.schemas.sensors import SensorReference

from flexmeasures.utils.flexmeasures_inflection import capitalize, pluralize
from flexmeasures.utils.unit_utils import ur, convert_units
from flexmeasures.utils.time_utils import to_calendar_offset


def initialize_df(
    columns: list[str],
    start: datetime,
    end: datetime,
    resolution: timedelta,
    inclusive: str = "left",
) -> pd.DataFrame:
    df = pd.DataFrame(
        index=initialize_index(start, end, resolution, inclusive), columns=columns
    )
    return df


def initialize_series(
    data: pd.Series | list[float] | np.ndarray | float | None,
    start: datetime,
    end: datetime,
    resolution: timedelta,
    inclusive: str = "left",
) -> pd.Series:
    s = pd.Series(index=initialize_index(start, end, resolution, inclusive), data=data)
    return s


def initialize_index(
    start: date | datetime | str,
    end: date | datetime | str,
    resolution: timedelta | str,
    inclusive: str = "left",
) -> pd.DatetimeIndex:
    return pd.date_range(
        start=start,
        end=end,
        freq=to_calendar_offset(resolution),
        inclusive=inclusive,
        name="datetime",
    )


def add_tiny_price_slope(
    orig_prices: pd.DataFrame,
    col_name: str = "event_value",
    d: float = 10**-4,
    order: Literal["asc", "desc"] = "asc",
) -> pd.DataFrame:
    """Add tiny price slope to col_name to represent e.g. inflation as a simple linear price increase.
    This is meant to break ties, when multiple time slots have equal prices, in favour of acting sooner.
    We penalise the future with at most d times the price spread (1 per thousand by default),
    divided over the number of planning steps.
    """
    prices = orig_prices.copy()
    price_spread = prices[col_name].max() - prices[col_name].min()
    if price_spread > 0:
        max_penalty = price_spread * d / len(prices)
    else:
        max_penalty = d / len(prices)
    if order == "asc":
        prices[col_name] = prices[col_name] + np.linspace(
            0, max_penalty, prices[col_name].size
        )
    elif order == "desc":
        prices[col_name] = prices[col_name] + np.linspace(
            max_penalty, 0, prices[col_name].size
        )
    else:
        raise ValueError(f"order must be 'asc' or 'desc', got '{order}'")
    return prices


def ensure_prices_are_not_empty(
    prices: pd.DataFrame,
    price_variable_quantity: Sensor | SensorReference | list[dict] | ur.Quantity | None,
):
    if prices.isnull().values.all() or prices.empty:
        error_message = "Prices unknown for planning window."
        if isinstance(price_variable_quantity, (Sensor, SensorReference)):
            error_message += f" (sensor {price_variable_quantity.id})"
        raise UnknownPricesException(error_message)


def extend_to_edges(
    df: pd.DataFrame | pd.Series,
    query_window: tuple[datetime, datetime],
    resolution: timedelta,
    kind_of_values: str = "price",
    sensor: Sensor = None,
    allow_trimmed_query_window: bool = False,
):
    """Values are extended to the edges of the query window.

    - The first available value serves as a naive backcasts.
    - The last available value serves as a naive forecast.
    """

    nan_values = df.isnull().values
    if (
        nan_values.any()
        or pd.Timestamp(df.index[0]).tz_convert("UTC")
        != pd.Timestamp(query_window[0]).tz_convert("UTC")
        or pd.Timestamp(df.index[-1]).tz_convert("UTC") + resolution
        != pd.Timestamp(query_window[-1]).tz_convert("UTC")
    ):
        if allow_trimmed_query_window:
            first_event_start = df.first_valid_index()
            last_event_end = df.last_valid_index() + resolution
            sensor_info = (
                f" (sensor {sensor.id})" if sensor and hasattr(sensor, "id") else ""
            )

            current_app.logger.warning(
                f"Prices partially unknown for planning window ({sensor_info}). "
                f"Trimming planning window (from {query_window[0]} until {query_window[-1]}) to {first_event_start} until {last_event_end}."
            )
        else:
            sensor_info = (
                f" (sensor {df.sensor.id})"
                if hasattr(df, "sensor") and hasattr(df.sensor, "id")
                else ""
            )
            current_app.logger.warning(
                f"{capitalize(pluralize(kind_of_values))} partially unknown for planning window ({sensor_info}). "
                f"Assuming the first {kind_of_values} is valid from the start of the planning window ({query_window[0]}), "
                f"and the last {kind_of_values} is valid until the end of the planning window ({query_window[-1]})."
            )
            index = initialize_index(
                start=query_window[0],
                end=query_window[1],
                resolution=resolution,
            )
            df = df.reindex(index)
            # or to also forward fill intermediate NaN values, use: df = df.ffill().bfill()
            df[: df.first_valid_index()] = df[
                df.index == df.first_valid_index()
            ].values[0]
            df[df.last_valid_index() :] = df[df.index == df.last_valid_index()].values[
                0
            ]
    return df


def get_power_values(
    query_window: tuple[datetime, datetime],
    resolution: timedelta,
    beliefs_before: datetime | None,
    sensor: Sensor | SensorReference,
    consumption_is_positive: bool | None = None,
) -> np.ndarray:
    """Get measurements or forecasts of an inflexible device represented by a power or energy sensor as an array of power values in MW.

    If the requested schedule lies in the future, the returned data will consist of (the most recent) forecasts (if any exist).
    If the requested schedule lies in the past, the returned data will consist of (the most recent) measurements (if any exist).
    The latter amounts to answering "What if we could have scheduled under perfect foresight?".

    :param query_window:    datetime window within which events occur (equal to the scheduling window)
    :param resolution:      timedelta used to resample the forecasts to the resolution of the schedule
    :param beliefs_before:  datetime used to indicate we are interested in the state of knowledge at that time
    :param sensor:          power sensor representing an energy flow out of the device,
                            or a SensorReference wrapping such a sensor with source filters
    :param consumption_is_positive: sign convention of the sensor's data, as determined by
                            the flex-context field the device was listed under
                            (``inflexible-consumption`` → True, ``inflexible-production`` → False);
                            None means the sign convention is read from the sensor's
                            ``consumption_is_positive`` attribute (the deprecated
                            ``inflexible-device-sensors`` field's behavior)
    :returns:               power measurements or forecasts (consumption is positive, production is negative)
    """
    if isinstance(sensor, SensorReference):
        underlying_sensor = sensor.sensor
        source_filters = dict(
            source_types=sensor.source_types,
            exclude_source_types=sensor.exclude_source_types,
            source=sensor.sources,
            source_account_ids=(
                [account.id for account in sensor.source_account]
                if sensor.source_account
                else None
            ),
        )
    else:
        underlying_sensor = sensor
        source_filters = {}
    search_kwargs = dict(
        event_starts_after=query_window[0],
        event_ends_before=query_window[1],
        resolution=resolution,
        beliefs_before=beliefs_before,
        most_recent_beliefs_only=True,
        one_deterministic_belief_per_event=True,
    )
    bdf: tb.BeliefsDataFrame = TimedBelief.search(
        underlying_sensor, **search_kwargs, **source_filters
    )
    index = initialize_index(query_window[0], query_window[1], resolution)
    df = simplify_index(bdf).reindex(index)
    if isinstance(sensor, SensorReference) and sensor.overriding_sources:
        # Overriding beliefs replace what the filters selected, where they hold a value, whether or not they pass the filters.
        overriding_bdf: tb.BeliefsDataFrame = TimedBelief.search(
            underlying_sensor,
            **search_kwargs,
            source=sensor.overriding_sources,
            beliefs_after=sensor.overriding_beliefs_after,
        )
        df = simplify_index(overriding_bdf).reindex(index).combine_first(df)
    if isinstance(sensor, SensorReference) and sensor.has_bounds:
        # Clean the readings in the sensor's own unit, before gaps are filled and units are converted.
        df["event_value"] = sensor.apply_bounds(df["event_value"].to_numpy())
    nan_values = df.isnull().values
    if nan_values.any() or df.empty:
        current_app.logger.warning(
            f"Assuming zero power values for (partially) unknown power values for planning window. (sensor {sensor.id})"
        )
        df = df.astype(float).fillna(0)

    series = convert_units(
        df.values,
        sensor.unit,
        "MW",
        event_resolution=sensor.event_resolution,
    )

    if consumption_is_positive is None:
        # FlexMeasures default is to store consumption as negative power values
        consumption_is_positive = underlying_sensor.get_attribute(
            "consumption_is_positive", False
        )
    if consumption_is_positive:
        return series

    return -series


def get_series_from_quantity_or_sensor(
    variable_quantity: Sensor | SensorReference | list[dict] | ur.Quantity,
    unit: ur.Quantity | str,
    query_window: tuple[datetime, datetime],
    resolution: timedelta,
    beliefs_before: datetime | None = None,
    as_instantaneous_events: bool = True,
    resolve_overlaps: str = "first",
    fill_sides: bool = False,
) -> pd.Series:
    """
    Get a time series given a quantity or sensor defined on a time window.

    :param variable_quantity:       Variable quantity measuring e.g. power capacity or efficiency.
                                    One of the following types:
                                    - a timely-beliefs Sensor recording the data
                                    - a :class:`~flexmeasures.data.schemas.sensors.SensorReference`
                                      wrapping a Sensor with optional source filters
                                    - a list of dictionaries representing a time series specification
                                    - a pint Quantity representing a fixed quantity
    :param unit:                    Unit of the output data.
    :param query_window:            Tuple representing the start and end of the requested data.
    :param resolution:              Time resolution of the requested data.
    :param beliefs_before:          Optional datetime used to indicate we are interested in the state of knowledge
                                    at that time.
    :param as_instantaneous_events: Optionally, convert to instantaneous events, in which case the passed resolution is
                                    interpreted as the desired frequency of the data.
    :param resolve_overlaps:        If time series segments overlap (e.g. when upsampling to instantaneous events),
                                    take the 'max', 'min' or 'first' value during overlapping time spans
                                    (or at instantaneous moments, such as at event boundaries).
    :param fill_sides:              If True, values are extended to the edges of the query window:
                                    - The first available value serves as a naive backcast.
                                    - The last available value serves as a naive forecast.
    :return:                        Pandas Series with the requested time series data.
    """

    start, end = query_window
    index = initialize_index(start=start, end=end, resolution=resolution)

    if isinstance(variable_quantity, ur.Quantity):
        if np.isnan(variable_quantity.magnitude):
            magnitude = np.nan
        else:
            magnitude = convert_units(
                variable_quantity.magnitude,
                str(variable_quantity.units),
                unit,
                resolution,
            )
        time_series = pd.Series(magnitude, index=index, name="event_value")
    elif isinstance(variable_quantity, SensorReference):
        # Sensor reference with optional source filters
        bdf: tb.BeliefsDataFrame = TimedBelief.search(
            variable_quantity.sensor,
            event_starts_after=query_window[0],
            event_ends_before=query_window[1],
            resolution=resolution,
            beliefs_before=beliefs_before,
            most_recent_beliefs_only=True,
            one_deterministic_belief_per_event=True,
            source_types=variable_quantity.source_types,
            exclude_source_types=variable_quantity.exclude_source_types,
            source=variable_quantity.sources,
            source_account_ids=(
                [a.id for a in variable_quantity.source_account]
                if variable_quantity.source_account
                else None
            ),
        )
        if variable_quantity.has_bounds:
            # Clean the readings in the sensor's own unit, before they are resampled, converted or defaulted.
            bdf["event_value"] = variable_quantity.apply_bounds(
                bdf["event_value"].to_numpy()
            )
        if as_instantaneous_events:
            bdf = bdf.resample_events(
                timedelta(0),
                boundary_policy=resolve_overlaps,
                keep_only_most_recent_belief=True,
            )
        time_series = simplify_index(bdf).reindex(index).squeeze(axis=1)
        time_series = convert_units(
            time_series, variable_quantity.unit, unit, resolution
        )
        if variable_quantity.default is not None:
            default_value = convert_units(
                variable_quantity.default.magnitude,
                str(variable_quantity.default.units),
                unit,
                resolution,
            )
            time_series = time_series.fillna(default_value)
        if fill_sides and time_series.notna().any():
            time_series = extend_to_edges(
                time_series, query_window=query_window, resolution=resolution
            )
    elif isinstance(variable_quantity, Sensor):
        bdf: tb.BeliefsDataFrame = TimedBelief.search(
            variable_quantity,
            event_starts_after=query_window[0],
            event_ends_before=query_window[1],
            resolution=resolution,
            # frequency=resolution,
            beliefs_before=beliefs_before,
            most_recent_beliefs_only=True,
            one_deterministic_belief_per_event=True,
        )
        if as_instantaneous_events:
            bdf = bdf.resample_events(
                timedelta(0),
                boundary_policy=resolve_overlaps,
                keep_only_most_recent_belief=True,
            )
        time_series = simplify_index(bdf).reindex(index).squeeze(axis=1)
        time_series = convert_units(
            time_series, variable_quantity.unit, unit, resolution
        )
        if fill_sides and time_series.notna().any():
            time_series = extend_to_edges(
                time_series, query_window=query_window, resolution=resolution
            )
    elif isinstance(variable_quantity, list):
        time_series = process_time_series_segments(
            index=index,
            variable_quantity=variable_quantity,
            unit=unit,
            resolution=resolution if not as_instantaneous_events else timedelta(0),
            resolve_overlaps=resolve_overlaps,
            fill_sides=fill_sides,
        )
    else:
        raise TypeError(
            f"quantity_or_sensor {variable_quantity} should be a pint Quantity or timely-beliefs Sensor"
        )

    return time_series


def process_time_series_segments(
    index: pd.DatetimeIndex,
    variable_quantity: list[dict],
    unit: str,
    resolution: timedelta,
    resolve_overlaps: str,
    fill_sides: bool = False,
) -> pd.Series:
    """
    Process a time series defined by a list of dicts, while resolving overlapping segments.

    :param index:               The index for the time series DataFrame.
    :param variable_quantity:   List of events, where each event is a dictionary containing:

                                - 'value': The value of the event (can be a Quantity or scalar).
                                - 'start': The start datetime of the event.
                                - 'end': The end datetime of the event.
    :param unit:                The unit to convert the value into if it's a Quantity.
    :param resolution:          The resolution to subtract from the 'end' to avoid overlap.
    :param resolve_overlaps:    How to handle overlaps (e.g., 'first', 'last', 'mean', etc.).
    :param fill_sides:          Whether to extend values to cover the whole index.
    :returns:                   A time series with resolved event values.
    """
    # Initialize a DataFrame to hold the segments
    time_series_segments = pd.DataFrame(
        np.nan, index=index, columns=list(range(len(variable_quantity)))
    )

    # Fill in the DataFrame with event values
    for segment, event in enumerate(variable_quantity):
        value = event["value"]
        if isinstance(value, ur.Quantity):
            # Convert value to the specified unit if it's a Quantity
            if np.isnan(value.magnitude):
                value = np.nan
            else:
                value = convert_units(
                    value.magnitude, str(value.units), unit, resolution
                )
        start = event["start"]
        end = event["end"]
        same_offset = start.utcoffset() == end.utcoffset()
        # If start and end have different UTC offsets (like crossing DST),
        # normalize them by converting to UTC.
        if not same_offset:
            if isinstance(start, datetime):
                start = start.astimezone(timezone.utc)
            else:
                start = start.tz_convert("UTC")
            if isinstance(end, datetime):
                end = end.astimezone(timezone.utc)
            else:
                end = end.tz_convert("UTC")
        # Assign the value to the corresponding segment in the DataFrame
        time_series_segments.loc[start : end - resolution, segment] = value

    # Resolve overlaps using the specified method
    if resolve_overlaps == "first":
        # Use backfill to fill NaNs with the first non-NaN value
        time_series = time_series_segments.astype(float).bfill(axis=1).iloc[:, 0]
    else:
        # Use the specified method to resolve overlaps (e.g., mean, max)
        time_series = getattr(time_series_segments, resolve_overlaps)(axis=1)

    if fill_sides:
        time_series = extend_to_edges(
            df=time_series,
            query_window=(index[0], index[-1] + resolution),
            resolution=resolution,
        )

    return time_series.rename("event_value")


def get_continuous_series_sensor_or_quantity(
    variable_quantity: Sensor | list[dict] | ur.Quantity | pd.Series | None,
    unit: ur.Quantity | str,
    query_window: tuple[datetime, datetime],
    resolution: timedelta,
    beliefs_before: datetime | None = None,
    min_value: float | int = np.nan,
    max_value: float | int | pd.Series = np.nan,
    as_instantaneous_events: bool = False,
    resolve_overlaps: str = "first",
    fill_sides: bool = False,
) -> pd.Series:
    """Creates a time series from a sensor, time series specification, or quantity within a specified window,
    making sure values stay within the domain [min_value, max_value].

    :param variable_quantity:       A sensor recording the data, a time series specification or a fixed quantity.
    :param unit:                    The desired unit of the data.
    :param query_window:            The time window (start, end) to query the data.
    :param resolution:              The resolution or time interval for the data.
    :param beliefs_before:          Timestamp for prior beliefs or knowledge.
    :param min_value:               Minimum value.
    :param max_value:               Maximum value (also replacing NaN values).
    :param as_instantaneous_events: optionally, convert to instantaneous events, in which case the passed resolution is
                                    interpreted as the desired frequency of the data.
    :param resolve_overlaps:        If time series segments overlap (e.g. when upsampling to instantaneous events),
                                    take the 'max', 'min' or 'first' value during overlapping time spans
                                    (or at instantaneous moments, such as at event boundaries).
    :param fill_sides:              If True, values are extended to the edges of the query window:
                                    - The first available value serves as a naive backcast.
                                    - The last available value serves as a naive forecast.
    :returns:                       time series data with missing values handled based on the chosen method.
    """
    if isinstance(variable_quantity, pd.Series):
        return variable_quantity
    if variable_quantity is None:
        variable_quantity = np.nan * ur.Quantity(unit)

    time_series = get_series_from_quantity_or_sensor(
        variable_quantity=variable_quantity,
        unit=unit,
        query_window=query_window,
        resolution=resolution,
        beliefs_before=beliefs_before,
        as_instantaneous_events=as_instantaneous_events,
        resolve_overlaps=resolve_overlaps,
        fill_sides=fill_sides,
    )

    # Apply upper limit
    time_series = nanmin_of_series_and_value(time_series, max_value)

    # Apply lower limit
    time_series = time_series.clip(lower=min_value)

    return time_series


def nanmin_of_series_and_value(s: pd.Series, value: float | pd.Series) -> pd.Series:
    """Perform a nanmin between a Series and a float."""
    if isinstance(value, pd.Series):
        # Avoid strange InvalidIndexError on .clip due to different "dtype"
        # pd.testing.assert_index_equal(value.index, s.index)
        # [left]:  datetime64[ns, +0000]
        # [right]: datetime64[ns, UTC]
        value = value.tz_convert("UTC")
        if not value.index.equals(s.index):
            # Pandas aligns on the index here, so leave that to pandas.
            return s.astype(float).fillna(value).clip(upper=value)
        limit = value.to_numpy(dtype=float, na_value=np.nan)
    elif isinstance(value, (int, float, np.number)):
        limit = float(value)
    else:
        return s.astype(float).fillna(value).clip(upper=value)

    # Same as fillna(limit).clip(upper=limit), on numpy arrays (a NaN limit does not clip).
    # This is much faster than going through pandas for each of these steps.
    values = s.to_numpy(dtype=float, na_value=np.nan)
    filled = np.where(np.isnan(values), limit, values)
    clipped = np.where(np.isnan(limit), filled, np.minimum(filled, limit))
    return pd.Series(clipped, index=s.index, name=s.name)


def initialize_energy_commitment(
    start: pd.Timestamp,
    end: pd.Timestamp,
    resolution: timedelta,
    market_prices: list[float],
) -> pd.DataFrame:
    """Model energy contract for the site."""
    commitment = initialize_df(
        columns=[
            "quantity",
            "downwards deviation price",
            "upwards deviation price",
            "group",
        ],
        start=start,
        end=end,
        resolution=resolution,
    )
    commitment["quantity"] = 0
    commitment["downwards deviation price"] = market_prices
    commitment["upwards deviation price"] = market_prices
    commitment["group"] = list(range(len(commitment)))
    return commitment


def initialize_device_commitment(
    start: pd.Timestamp,
    end: pd.Timestamp,
    resolution: timedelta,
    device: int,
    target_datetime: str,
    target_value: float,
    soc_at_start: float,
    soc_target_penalty: float,
) -> pd.DataFrame:
    """Model penalties for demand unmet per device."""
    stock_commitment = initialize_df(
        columns=[
            "quantity",
            "downwards deviation price",
            "upwards deviation price",
            "group",
        ],
        start=start,
        end=end,
        resolution=resolution,
    )
    stock_commitment.loc[target_datetime, "quantity"] = target_value - soc_at_start
    stock_commitment["downwards deviation price"] = -soc_target_penalty
    stock_commitment["upwards deviation price"] = soc_target_penalty
    stock_commitment["group"] = list(range(len(stock_commitment)))
    stock_commitment["device"] = device
    stock_commitment["class"] = StockCommitment
    return stock_commitment


@contextmanager
def solver_output_kept_off_our_log_handlers(solver) -> Iterator[None]:
    """Show an appsi solver's console output once, without passing it through the application's log handlers.

    Pyomo's appsi solvers (e.g. ``appsi_highs``) solve inside ``capture_output(capture_fd=True)``,
    which points file descriptors 1 and 2 at a pipe that a reader thread drains into ``config.solver_output_logger``.
    By default, that is a Pyomo logger that propagates to the root,
    so a console handler writes each line back into the pipe it came from.
    Lines then pile up with one more prefix per pass,
    and once a line no longer fits in the pipe, the reader thread blocks on its own write while holding the handler's lock,
    which hangs the next thread that logs (see issue #2742).

    So we hand the solver a logger of its own, whose one handler writes to a copy of stdout taken before the capture starts.
    Whatever reaches the captured descriptors then appears on the console exactly once:
    the solver's log, when ``output_flag`` lets HiGHS print one (see :func:`~flexmeasures.data.models.planning.scheduling_problem.solver_options`),
    and anything our own handlers wrote there during the solve, such as Pyomo's warnings, already formatted by them.
    """
    config = getattr(solver, "config", None)
    if config is None or "solver_output_logger" not in config:
        # Not an appsi solver, so nothing captures its output into a logger.
        yield
        return

    # Instantiated directly rather than through logging.getLogger, so that it is registered nowhere:
    # it has no parent to propagate to, and no logging setup can give it another handler or level.
    solver_output_logger = logging.Logger(f"{__name__}.solver_output")
    try:
        console = os.fdopen(os.dup(sys.stdout.fileno()), "w")
    except (AttributeError, OSError, ValueError):
        # stdout has no descriptor to copy (e.g. it was swapped for an in-memory stream),
        # so there is no console to show the output on.
        console = None
        solver_output_logger.addHandler(logging.NullHandler())
    else:
        solver_output_logger.addHandler(logging.StreamHandler(console))
    config.solver_output_logger = solver_output_logger
    try:
        yield
    finally:
        if console is not None:
            console.close()


def evaluate_curve(
    curve: list[list[float]],
    deviation: float,
    plan: float | None = None,
    tolerance: float = 1e-9,
) -> float:
    """The setpoint a reaction curve gives for a deviation, as a client evaluates it (see :ref:`reaction_rules`).

    The curve is a list of ``[deviation, setpoint]`` pairs with ascending deviations.
    The setpoint is linear between two points and flat beyond the first and last point;
    a repeated deviation is a jump, and right at a jump the setpoint on the side of zero deviation applies.
    A deviation within ``tolerance`` of a jump counts as right at it, so that a rounding error does not decide the side.
    A jump at exactly zero deviation has no such side: there, the setpoint nearest the plan applies, so the device keeps to its plan.
    Without a plan, it is the first of the jump's points, as the scheduler stores its consumption-positive curves.

    :param curve:      The curve's points.
    :param deviation:  The deviation from the reference.
    :param plan:       The device's scheduled value, in the curve's unit and sign convention; needed only for a jump at exactly zero deviation.
    :param tolerance:  The largest difference in deviation still taken as the same deviation, at a jump.
    :returns:          The setpoint.
    """
    deviations = [point[0] for point in curve]
    setpoints = [point[1] for point in curve]
    # Two or more points at this deviation are a jump.
    # A device earlier in the chain may move just enough to keep the deviation right there, so a rounding error must not decide the side.
    at = [i for i, d in enumerate(deviations) if abs(d - deviation) <= tolerance]
    if len(at) > 1:
        if abs(deviation) <= tolerance and plan is not None:
            # A jump at exactly zero deviation: the point nearest the plan.
            return min((setpoints[i] for i in at), key=lambda s: abs(s - plan))
        # The point nearer zero deviation: the last one coming from below zero, the first one coming from above.
        return setpoints[at[-1]] if deviation < -tolerance else setpoints[at[0]]
    if deviation <= deviations[0]:
        return setpoints[0]
    if deviation >= deviations[-1]:
        return setpoints[-1]
    for i in range(len(deviations) - 1):
        d0, d1 = deviations[i], deviations[i + 1]
        if d0 <= deviation < d1:
            return setpoints[i] + (setpoints[i + 1] - setpoints[i]) * (
                deviation - d0
            ) / (d1 - d0)
    return setpoints[-1]


def curve_reach(curve: list[list[float]], tolerance: float = 1e-9) -> list[list[float]]:
    """The setpoints a reaction curve can give, as sorted, disjoint ``[min, max]`` ranges.

    Each segment between two points of distinct deviations reaches the setpoints between its ends; a single point reaches just its setpoint.
    Two points whose deviations differ by no more than ``tolerance`` are a jump, not a segment: float noise must not fill a hole between two modes.

    :param curve:      The curve's points, ``[deviation, setpoint]`` with ascending deviations.
    :param tolerance:  The largest difference in deviation still taken as the same deviation.
    :returns:          The ranges.
    """
    ranges = [[point[1], point[1]] for point in curve]
    for (d0, s0), (d1, s1) in zip(curve, curve[1:]):
        if d1 - d0 > tolerance:
            ranges.append([min(s0, s1), max(s0, s1)])
    merged: list[list[float]] = []
    for low, high in sorted(ranges):
        if merged and low <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], high)
        else:
            merged.append([low, high])
    return merged
