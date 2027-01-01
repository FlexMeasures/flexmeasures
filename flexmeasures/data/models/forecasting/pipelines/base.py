from __future__ import annotations

import logging
from datetime import datetime, timedelta
from functools import reduce

import numpy as np
import pandas as pd
from darts import TimeSeries
from timely_beliefs import utils as tb_utils

from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.models.forecasting.exceptions import NotEnoughDataException
from flexmeasures.data.models.forecasting.utils import should_smooth, smooth_averages
from flexmeasures.data.schemas.sensors import SensorReference
from flexmeasures.utils.time_utils import floor_to_resolution, typical_length


class _AnnotationRegressorProxy:
    """Minimal proxy so annotation regressors can reuse sensor-based pipeline utilities.

    Provides event_resolution and basic attributes expected by detect_and_fill_missing_values.
    """

    def __init__(self, name: str, event_resolution):
        self.name = name
        self.id = f"annotation:{name}"
        self.event_resolution = event_resolution


def _entity_id(entity_or_id):
    """Return an entity ID from a deserialized model object or a plain ID."""
    return getattr(entity_or_id, "id", entity_or_id)


def _bound_input_series(
    series: TimeSeries,
    sensor_or_reference: Sensor | SensorReference,
) -> TimeSeries:
    """Clean a filled input series against the bounds carried by its reference.

    Bounding runs after gap filling, so a value interpolated across a gap is bounded too.
    A plain sensor, or a reference that asks for no cleaning, leaves the series untouched.

    :param sensor_or_reference: The regressor or target the series was read from.
    :returns:                   The series, with its values snapped and clipped.
    """
    if (
        not isinstance(sensor_or_reference, SensorReference)
        or not sensor_or_reference.has_bounds
    ):
        return series
    return series.map(sensor_or_reference.apply_bounds)


def _sensor_and_source_filters(
    sensor_or_reference: Sensor | SensorReference,
) -> tuple[Sensor, dict]:
    """Return the underlying sensor and belief-search filters of a regressor or of the target sensor."""
    if not isinstance(sensor_or_reference, SensorReference):
        return sensor_or_reference, {}

    source_filters = {
        "source_types": sensor_or_reference.source_types,
        "exclude_source_types": sensor_or_reference.exclude_source_types,
        "source": sensor_or_reference.sources,
        "source_account_ids": (
            [account.id for account in sensor_or_reference.source_account]
            if sensor_or_reference.source_account is not None
            else None
        ),
    }
    return sensor_or_reference.sensor, {
        key: value for key, value in source_filters.items() if value is not None
    }


def _source_filter_fingerprint(source_filters: dict) -> tuple:
    """Return a hashable fingerprint of the source filters of a belief search.

    Data sources and accounts are represented by their ID,
    so that equal filters fingerprint equally even when they hold distinct model instances.
    Filters holding several values are applied as SQL ``IN`` criteria, which are insensitive to the order of the values,
    so those are sorted before fingerprinting.
    The order of an explicit list of sources still decides which of two colliding beliefs wins,
    but that is settled per regressor in ``_resolve_source_collisions``, after the shared frame has been loaded.
    """
    fingerprint = []
    for filter_name in sorted(source_filters):
        value = source_filters[filter_name]
        if isinstance(value, (list, tuple, set, frozenset)):
            fingerprint.append(
                (
                    filter_name,
                    tuple(
                        sorted(
                            (_entity_id(item) for item in value),
                            key=lambda item: (type(item).__name__, str(item)),
                        )
                    ),
                )
            )
        else:
            fingerprint.append((filter_name, _entity_id(value)))
    return tuple(fingerprint)


def _belief_search_key(search: dict) -> tuple:
    """Return a hashable key identifying a belief search.

    Two entries with equal keys ask the database exactly the same question,
    so one query can serve both.
    """
    sensor = search["sensor"]
    return (
        sensor.id if sensor.id is not None else ("unsaved sensor", id(sensor)),
        search["event_starts_after"],
        search["event_ends_before"],
        search["most_recent_beliefs_only"],
        search["beliefs_before"],
        _source_filter_fingerprint(search["source_filters"]),
    )


def _drop_source_types(
    df: pd.DataFrame, excluded_source_types: list[str]
) -> pd.DataFrame:
    """Drop the beliefs recorded by sources of the given types.

    Because beliefs are loaded with ``one_deterministic_belief_per_event_per_source=True``,
    the frame holds one row per event per source, rather than one row per event.
    Dropping the rows of the excluded source types therefore yields exactly what the same search with ``exclude_source_types`` returns:
    no event is lost that another source also recorded a belief about.
    """
    if df.empty:
        return df
    sources = df.index.get_level_values("source")
    kept = np.fromiter(
        (source.type not in excluded_source_types for source in sources),
        dtype=bool,
        count=len(sources),
    )
    if kept.all():
        return df
    return df[kept]


def _start_overlapping_reading_at(
    event_starts: pd.DatetimeIndex, window_start: datetime
) -> tuple[pd.DatetimeIndex, np.ndarray]:
    """Let the reading that is ongoing at the start of the window start there.

    A reading with a coarser resolution than the target's may have started before the window, while still covering its first rows.

    :param event_starts:    Event starts of the loaded readings.
    :param window_start:    Start of the window for which readings are loaded.
    :returns:               The event starts, none of them before the window,
                            and a mask of the readings to keep, which leaves out those that ended by the start of the window.
    """
    is_early = np.asarray(event_starts < window_start)
    if not is_early.any():
        return event_starts, np.ones(len(event_starts), dtype=bool)
    # Only the last reading to start by the window's start is ongoing.
    # An earlier one can be loaded, too, where a day is shorter than its sensor's resolution, due to a daylight saving time change.
    ongoing_start = event_starts[np.asarray(event_starts <= window_start)].max()
    is_kept = np.asarray(event_starts >= ongoing_start)
    return event_starts.where(~is_early, pd.Timestamp(window_start)), is_kept


def _realized_column(name: str) -> str:
    """Name of the column that flags which of a regressor's beliefs are realized."""
    return f"{name}__realized"


def _resolve_source_collisions(
    df: pd.DataFrame,
    regressor: Sensor | SensorReference,
) -> pd.DataFrame:
    """Keep a single belief per (event_start, belief_time) pair.

    Several selected sources may record a belief about the same event at the same
    belief time. Which belief is kept is decided as follows:

    - If the regressor reference lists explicit ``sources``, their list order decides:
      the first listed source wins.
    - Otherwise, the source with the highest ID wins. Latest source versions within
      each source family have already been selected while loading beliefs.

    Deduplicating here, before the source column is dropped, also prevents duplicated
    (event_start, belief_time) keys from multiplying rows through the outer join over
    regressors in ``load_data_all_beliefs``.
    """
    if not df.duplicated(subset=["event_start", "belief_time"]).any():
        return df
    explicit_sources = (
        regressor.sources if isinstance(regressor, SensorReference) else None
    )
    if explicit_sources:
        rank = {}
        for position, source in enumerate(explicit_sources):
            rank.setdefault(source.id, position)
        precedence = df["source"].map(lambda s: (rank.get(s.id, len(rank)), s.id))
        first_wins = True
    else:
        precedence = df["source"].map(lambda source: source.id)
        first_wins = False  # sort descending: the highest source ID wins
    return (
        df.assign(_precedence=precedence)
        .sort_values(
            by=["event_start", "belief_time", "_precedence"],
            ascending=[True, True, first_wins],
            kind="mergesort",
        )
        .drop_duplicates(subset=["event_start", "belief_time"], keep="first")
        .drop(columns=["_precedence"])
        .sort_values(by=["event_start", "belief_time"], kind="mergesort")
        .reset_index(drop=True)
    )


class BasePipeline:
    """
    Base class for Train and Predict pipelines.

    This class handles loading and preprocessing time series data for training or
    prediction, including missing value handling and splitting into regressors (X)
    and target (y).

    ## Covariate semantics
    Data for `past_covariates` and `future_covariates` is loaded broadly enough to cover:
    - from the beginning of the training/predict period,
    - through the end of the predict period,
    - plus `max_forecast_horizon` (needed for the last forecast step).

    Later, `split_data_all_beliefs` and `_generate_splits` slice this superset into
    per-horizon inputs:

    - **Past covariates**: realized (historical) data aligned up to each split's `target_end`
      (just before the predicted step), selecting the most recent belief per event_start.
    - **Future covariates**: realized data up to `target_end` plus forecasts up to
      `target_end + max_forecast_horizon`, selecting the most recent belief per event_start.
    - **Target series**: realized target values from `target_start` through `target_end`
      (the conditioning context for forecasting).

    Parameters
    ----------
    past_regressors : list[Sensor | SensorReference]
        Sensors or sensor references used only as historical (past) covariates.
    future_regressors : list[Sensor | SensorReference]
        Sensors or sensor references used as future covariates (with forecast data).
    target : str
        Name of the target sensor (key in `sensors`).
    n_steps_to_predict : int
        Number of forecast iterations (steps at target resolution).
    max_forecast_horizon : int
        Maximum look-ahead horizon, in steps of the target resolution.
    event_starts_after / event_ends_before : datetime | None
        Time boundaries for loading sensor events.
    """

    def __init__(
        self,
        target_sensor: Sensor | SensorReference,
        future_regressors: list[Sensor | SensorReference],
        past_regressors: list[Sensor | SensorReference],
        n_steps_to_predict: int,
        max_forecast_horizon: int,
        forecast_frequency: int,
        event_starts_after: datetime | None = None,
        event_ends_before: datetime | None = None,
        save_belief_time: datetime | None = None,
        beliefs_before: datetime | None = None,
        regressors_known_until: datetime | None = None,
        predict_start: datetime | None = None,
        predict_end: datetime | None = None,
        missing_threshold: float = 1.0,
        annotation_regressors: list[dict] | None = None,
        fill_target_gaps: bool = True,
    ) -> None:
        self.future = future_regressors
        self.past = past_regressors
        self.n_steps_to_predict = n_steps_to_predict
        self.max_forecast_horizon = max_forecast_horizon
        # rounds up so we get the number of viewpoints, each `forecast_frequency` apart
        self.number_of_viewpoints = (
            self.n_steps_to_predict + forecast_frequency - 1
        ) // forecast_frequency
        self.event_starts_after = event_starts_after
        self.event_ends_before = event_ends_before
        self.save_belief_time = (
            save_belief_time  # non floored belief time to save forecasts with
        )
        # Restrict the first viewpoint's input data to beliefs recorded before this time, which moves along with each later viewpoint.
        self.beliefs_before = beliefs_before
        # Up to when the first viewpoint may read beliefs about its regressors, which defaults to where its target's history ends.
        # The two differ if the target lags behind, as a meter that reports late does.
        self.regressors_known_until = regressors_known_until
        self.target_sensor = target_sensor
        self.target = f"{target_sensor.name} (ID: {target_sensor.id})_target"
        self.future_regressors = [
            f"{_sensor_and_source_filters(regressor)[0].name} (ID: {regressor.id})_FR-{idx}"
            for idx, regressor in enumerate(self.future)
        ]
        self.past_regressors = [
            f"{_sensor_and_source_filters(regressor)[0].name} (ID: {regressor.id})_PR-{idx}"
            for idx, regressor in enumerate(self.past)
        ]
        self.predict_start = predict_start if predict_start else None
        self.predict_end = predict_end if predict_end else None
        self.max_forecast_horizon_in_hours = (
            self.max_forecast_horizon
            * self.target_sensor.event_resolution.total_seconds()
            / 3600
        )  # convert max_forecast_horizon to hours
        self.forecast_frequency = forecast_frequency
        self.missing_threshold = missing_threshold
        # A model that reads missing values itself (see BaseModel.reads_missing_values) is better off with the target's gaps left as they are.
        self.fill_target_gaps = fill_target_gaps
        self.annotation_regressors = annotation_regressors or []
        # Build column names and proxy objects for annotation regressors
        # Use `or` so that None or empty-string names fall back to the default.
        self.annotation_regressor_proxies = [
            _AnnotationRegressorProxy(
                name=spec.get("name") or f"annotation_regressor_{i}",
                event_resolution=target_sensor.event_resolution,
            )
            for i, spec in enumerate(self.annotation_regressors)
        ]
        self.annotation_regressor_names = [
            f"{proxy.name} (annotation)_AR-{i}"
            for i, proxy in enumerate(self.annotation_regressor_proxies)
        ]
        # Per annotation regressor, the belief time and value of each event start.
        # Belief time is NaT where the annotation records none, meaning "always known".
        self._annotation_belief_times: dict[str, pd.Series] = {}
        self._annotation_values: dict[str, pd.Series] = {}
        # Resolution of each regressor column's sensor
        self._regressor_resolutions = {
            name: _sensor_and_source_filters(regressor)[0].event_resolution
            for name, regressor in zip(
                self.future_regressors + self.past_regressors, self.future + self.past
            )
        }

    def _regressor_frame(
        self,
        df: pd.DataFrame,
        regressor_columns: list[str],
        other_columns: list[str] | None = None,
    ) -> pd.DataFrame:
        """Select regressor columns from the loaded data, each with the flags telling which of its beliefs are realized.

        ``load_data_all_beliefs`` flags realized beliefs by their sensor's knowledge horizon.
        Where a frame lacks these flags, the default knowledge horizon is assumed,
        under which a belief is realized once its event has ended.

        :param df:                  Frame with "event_start", "belief_time" and the given columns.
        :param regressor_columns:   Regressor columns to select with their realized flags.
        :param other_columns:       Further columns to select, without flags (such as annotation regressors).
        :returns:                   Frame with the selected columns and a boolean realized flag per regressor column.
        """
        frame = df[
            ["event_start", "belief_time"] + regressor_columns + (other_columns or [])
        ].copy()
        for column in regressor_columns:
            flag = _realized_column(column)
            if flag in df.columns:
                # Rows holding another sensor's belief have no flag, and no value for this column either
                frame[flag] = df[flag].eq(True)
            else:
                frame[flag] = (
                    df["belief_time"]
                    >= df["event_start"] + self._regressor_resolutions[column]
                )
        return frame

    def _annotation_values_known_at(
        self, col_name: str, event_starts: pd.Series, vantage_point: pd.Timestamp
    ) -> pd.Series | None:
        """Annotation regressor values as they were known at ``vantage_point``.

        Annotations carry their own belief time (``Annotation.belief_time``), which may
        be NULL. A NULL belief time means the annotation is assumed to have always been
        known -- the case for the public-holiday calendars written by
        ``flexmeasures add holidays``, which record no belief time. Annotations that do
        carry a belief time are only visible from that moment on; before it, the
        regressor reads 0, because we did not yet know about the event.

        :param col_name:        Annotation regressor column.
        :param event_starts:    Event starts to return values for.
        :param vantage_point:   The moment the forecast is made.
        :returns:               Values aligned to ``event_starts``, or None if this
                                regressor was not loaded from the database (in which
                                case the caller keeps whatever it already has).
        """
        belief_times = self._annotation_belief_times.get(col_name)
        values = self._annotation_values.get(col_name)
        if belief_times is None or values is None:
            return None

        known = belief_times.isna() | (belief_times <= vantage_point)
        visible = values.where(known, 0.0)
        return event_starts.map(visible)

    def _search_beliefs_per_entry(
        self,
        sensor_names: list[str],
        sensors: list[Sensor | SensorReference],
        beliefs_before: datetime | None = None,
    ) -> tuple[list[tuple], dict[tuple, pd.DataFrame]]:
        """Load the beliefs each pipeline entry needs, querying each distinct search only once.

        A sensor is commonly listed more than once, most notably in the autoregressive case, where the target sensor is also one of its own past regressors.
        Entries that ask the database the same question share a single query,
        and a target entry can be served by filtering the frame of an otherwise identical search that did not exclude forecasters.

        :param sensor_names:    Column name per entry, in the order the entries are loaded.
        :param sensors:         Sensor or sensor reference per entry, in the same order.
        :param beliefs_before:  Only load beliefs recorded by this time. Defaults to the pipeline's own limit, if it has one.
        :returns:               The entries as (name, sensor or sensor reference, search key) tuples, and the loaded beliefs per search key.
        """
        if beliefs_before is None:
            beliefs_before = self.beliefs_before
        entries = []
        searches: dict[tuple, dict] = {}
        for name, regressor_or_sensor in zip(sensor_names, sensors):
            sensor, source_filters = _sensor_and_source_filters(regressor_or_sensor)

            sensor_event_ends_before = self.event_ends_before
            sensor_event_starts_after = self.event_starts_after

            most_recent_beliefs_only = True
            # Extend time range for future regressors
            if regressor_or_sensor in self.future:
                sensor_event_ends_before = self.event_ends_before + pd.Timedelta(
                    hours=self.max_forecast_horizon_in_hours
                )

                most_recent_beliefs_only = False  # load all beliefs available to include forecasts available at each timestamp

            if name == self.target and not source_filters:
                # Exclude forecasters from the target data to avoid training on forecasts.
                # A target given as a source-filtered reference says which sources hold the truth,
                # so its own filters are used as given, and this default is not added on top.
                source_filters["exclude_source_types"] = ["forecaster"]

            search = dict(
                sensor=sensor,
                event_starts_after=sensor_event_starts_after,
                event_ends_before=sensor_event_ends_before,
                most_recent_beliefs_only=most_recent_beliefs_only,
                beliefs_before=beliefs_before,
                source_filters=source_filters,
            )
            search_key = _belief_search_key(search)
            searches.setdefault(search_key, search)
            entries.append((name, regressor_or_sensor, search_key))

        # A search that excludes source types is derivable from an otherwise identical search that does not, by dropping the rows of the excluded types.
        derivations: dict[tuple, tuple] = {}
        for search_key, search in searches.items():
            excluded_source_types = search["source_filters"].get("exclude_source_types")
            if not excluded_source_types:
                continue
            base_search = dict(
                search,
                source_filters={
                    filter_name: value
                    for filter_name, value in search["source_filters"].items()
                    if filter_name != "exclude_source_types"
                },
            )
            base_search_key = _belief_search_key(base_search)
            if base_search_key in searches:
                derivations[search_key] = (base_search_key, excluded_source_types)

        beliefs_per_search: dict[tuple, pd.DataFrame] = {}
        for search_key, search in searches.items():
            if search_key in derivations:
                continue
            beliefs_per_search[search_key] = search["sensor"].search_beliefs(
                event_starts_after=search["event_starts_after"],
                event_ends_before=search["event_ends_before"],
                most_recent_beliefs_only=search["most_recent_beliefs_only"],
                beliefs_before=search["beliefs_before"],
                one_deterministic_belief_per_event_per_source=True,
                **search["source_filters"],
            )
        for search_key, (base_search_key, excluded_source_types) in derivations.items():
            beliefs_per_search[search_key] = _drop_source_types(
                beliefs_per_search[base_search_key], excluded_source_types
            )

        logging.debug(
            "Loaded beliefs for %d pipeline entries with %d queries.",
            len(entries),
            len(searches) - len(derivations),
        )
        return entries, beliefs_per_search

    def load_data_all_beliefs(
        self, beliefs_before: datetime | None = None
    ) -> pd.DataFrame:
        """
        This function fetches data for each sensor.
        If a sensor is listed as a future regressor, it fetches all available beliefs (including forecasts).

        :param beliefs_before:  Only load beliefs recorded by this time. Defaults to the pipeline's own limit, if it has one.

        Returns:
        - pd.DataFrame: A DataFrame containing all the data from each sensor.
        """
        logging.debug(
            "Loading all data from %s",
            {
                "Future regressors": [s.id for s in self.future],
                "Past regressors": [s.id for s in self.past],
                "Target": self.target_sensor.id,
            },
        )

        sensor_dfs = []
        sensor_names = self.future_regressors + self.past_regressors + [self.target]
        sensors = self.future + self.past + [self.target_sensor]
        entries, beliefs_per_search = self._search_beliefs_per_entry(
            sensor_names, sensors, beliefs_before
        )
        for name, regressor_or_sensor, search_key in entries:
            sensor, _ = _sensor_and_source_filters(regressor_or_sensor)
            logging.debug(f"Loading data for {name} (sensor ID {sensor.id})")

            df = beliefs_per_search[search_key]
            # A belief is realized once its belief horizon is zero or negative,
            # i.e. once it is recorded at or after the knowledge time that its sensor's knowledge horizon sets, as timely-beliefs defines it.
            # This is computed before event starts are floored onto the target's slots, which would move the knowledge times.
            df["is_realized"] = np.asarray(df.belief_horizons <= timedelta(0))
            try:
                # We floor event starts to the target sensor's resolution so they align in time.
                # Readings with a coarser resolution are spread over the rows they cover later on, when filling missing values.
                floored = floor_to_resolution(
                    df.event_starts, self.target_sensor.event_resolution
                )
                if self.event_starts_after is not None and typical_length(
                    sensor.event_resolution
                ) > typical_length(self.target_sensor.event_resolution):
                    floored, is_kept = _start_overlapping_reading_at(
                        floored, self.event_starts_after
                    )
                    df, floored = df[is_kept], floored[is_kept]
                df = tb_utils.replace_multi_index_level(df, "event_start", floored)
            except Exception as e:
                logging.warning(f"Error during custom resample for {name}: {e}")

            df = df.reset_index()
            df = _resolve_source_collisions(df, regressor_or_sensor)
            df_filtered = df[
                ["event_start", "belief_time", "event_value", "is_realized"]
            ].rename(
                columns={"event_value": name, "is_realized": _realized_column(name)},
            )

            sensor_dfs.append(df_filtered)

        if len(sensor_dfs) == 1:
            data_pd = sensor_dfs[0]
        else:
            # When using future_covariate, the last day in its sensor_df extends beyond
            # the target and past regressors by "max_forecast_horizon."
            # To ensure we retain these additional future regressor records,
            # we use an outer join to merge all sensor_dfs DataFrames on the "event_start" and "belief_time" columns.

            data_pd = reduce(
                lambda left, right: pd.merge(
                    left, right, on=["event_start", "belief_time"], how="outer"
                ),
                sensor_dfs,
            )
            data_pd = data_pd.sort_values(
                by=["event_start", "belief_time"]
            ).reset_index(drop=True)
        data_pd["event_start"] = pd.to_datetime(
            data_pd["event_start"], utc=True
        ).dt.tz_localize(None)
        data_pd["belief_time"] = pd.to_datetime(
            data_pd["belief_time"], utc=True
        ).dt.tz_localize(None)

        # Append annotation regressors as future covariates
        if self.annotation_regressors:
            ann_end = self.event_ends_before + pd.Timedelta(
                hours=self.max_forecast_horizon_in_hours
            )
            for spec, col_name in zip(
                self.annotation_regressors, self.annotation_regressor_names
            ):
                ann_df = self._load_annotation_regressor_df(
                    spec=spec,
                    col_name=col_name,
                    start=self.event_starts_after,
                    end=ann_end,
                )
                if not ann_df.empty:
                    data_pd = data_pd.merge(
                        ann_df[["event_start", col_name]],
                        on="event_start",
                        how="outer",
                    )
                    data_pd[col_name] = data_pd[col_name].fillna(0.0)
            data_pd = data_pd.sort_values(
                by=["event_start", "belief_time"], na_position="last"
            ).reset_index(drop=True)
            logging.debug(
                "Added %d annotation regressor(s) to data: %s",
                len(self.annotation_regressors),
                self.annotation_regressor_names,
            )

        return data_pd

    def _load_annotation_regressor_df(
        self,
        spec: dict,
        col_name: str,
        start: datetime,
        end: datetime,
    ) -> pd.DataFrame:
        """Load an annotation regressor as a binary 0/1 time series DataFrame.

        Queries annotations for the given account, asset, or sensor, then marks each
        time step at the target sensor's resolution as 1 (if an annotation
        covers it) or 0 (otherwise).

        Each event start keeps the belief time of the annotation covering it, or NaT
        where the annotation records none, which is read as "always known". That makes
        annotations suitable as future covariates for events known ahead of time, such
        as public holidays, without overstating when they became known.

        :param spec:      Dict with 'account', 'asset', or 'sensor' (ID), and optionally
                          'annotation_type' (default: 'holiday') and 'name'.
        :param col_name:  Column name to use in the returned DataFrame.
        :param start:     Start of the time range (inclusive).
        :param end:       End of the time range (exclusive).
        :returns:         DataFrame with columns [event_start, belief_time, col_name].
        """
        from flexmeasures.data import db
        from flexmeasures.data.queries.annotations import (
            query_asset_annotations,
            query_account_annotations,
            query_sensor_annotations,
        )

        annotation_type = spec.get("annotation_type", "holiday")
        account_id = _entity_id(spec.get("account"))
        asset_id = _entity_id(spec.get("asset"))
        sensor_id = _entity_id(spec.get("sensor"))

        if account_id is not None:
            query = query_account_annotations(
                account_id=account_id,
                annotations_after=start,
                annotations_before=end,
                annotation_type=annotation_type,
            )
        elif asset_id is not None:
            query = query_asset_annotations(
                asset_id=asset_id,
                annotations_after=start,
                annotations_before=end,
                annotation_type=annotation_type,
            )
        elif sensor_id is not None:
            query = query_sensor_annotations(
                sensor_id=sensor_id,
                annotations_after=start,
                annotations_before=end,
                annotation_type=annotation_type,
            )
        else:
            logging.warning(
                "Annotation regressor spec %r (column: %s) has no 'account', 'asset', or 'sensor'; skipping.",
                spec,
                col_name,
            )
            return pd.DataFrame(columns=["event_start", "belief_time", col_name])

        annotations = db.session.execute(query).scalars().all()

        # Build the full time index at target resolution.
        # Normalise start/end to UTC first so pd.date_range never sees two
        # tz-aware endpoints with different UTC offsets (e.g. CET vs CEST).
        resolution = self.target_sensor.event_resolution
        start_utc = (
            pd.Timestamp(start).tz_convert("UTC")
            if pd.Timestamp(start).tzinfo
            else pd.Timestamp(start, tz="UTC")
        )
        end_utc = (
            pd.Timestamp(end).tz_convert("UTC")
            if pd.Timestamp(end).tzinfo
            else pd.Timestamp(end, tz="UTC")
        )
        time_index = pd.date_range(
            start=start_utc, end=end_utc, freq=resolution, inclusive="left"
        )
        # Strip timezone info to match the convention in load_data_all_beliefs
        time_index = time_index.tz_localize(None)

        binary = pd.Series(0.0, index=time_index, name=col_name)
        # Belief time per event start. NaT means "always known", which is both the
        # default for events no annotation covers and the value we keep for annotations
        # that record no belief time of their own.
        belief_times = pd.Series(pd.NaT, index=time_index, dtype="datetime64[ns]")

        for ann in annotations:
            ann_start = pd.Timestamp(ann.start)
            ann_end = pd.Timestamp(ann.end)
            if ann_start.tzinfo is not None:
                ann_start = ann_start.tz_convert("UTC").tz_localize(None)
            if ann_end.tzinfo is not None:
                ann_end = ann_end.tz_convert("UTC").tz_localize(None)
            mask = (binary.index >= ann_start) & (binary.index < ann_end)
            binary.loc[mask] = 1.0

            ann_belief_time = pd.NaT
            if ann.belief_time is not None:
                ann_belief_time = pd.Timestamp(ann.belief_time)
                if ann_belief_time.tzinfo is not None:
                    ann_belief_time = ann_belief_time.tz_convert("UTC").tz_localize(
                        None
                    )
            # Where annotations overlap, the event becomes known as soon as the
            # earliest of them does; a NaT (always known) therefore wins outright.
            overlapping = mask & belief_times.notna()
            belief_times.loc[mask & ~overlapping] = ann_belief_time
            if ann_belief_time is pd.NaT or pd.isna(ann_belief_time):
                belief_times.loc[overlapping] = pd.NaT
            else:
                belief_times.loc[overlapping] = belief_times.loc[overlapping].clip(
                    upper=ann_belief_time
                )

        self._annotation_belief_times[col_name] = belief_times
        self._annotation_values[col_name] = binary

        df = pd.DataFrame(
            {
                "event_start": time_index,
                "belief_time": belief_times.values,
                col_name: binary.values,
            }
        )
        return df

    def split_data_all_beliefs(  # noqa: C901
        self, df: pd.DataFrame, is_predict_pipeline: bool = False
    ) -> tuple[
        list[TimeSeries] | None,
        list[TimeSeries] | None,
        list[TimeSeries],
        list[pd.Timestamp],
    ]:
        """
        Split the loaded sensor DataFrame into past covariates, future covariates,
        and target series across one or more simulated forecast times ("belief times").

        This is the main entry point for preparing model inputs. It:
        - Handles the autoregressive case (no regressors).
        - Or delegates to `_generate_splits`, which applies the sliding-window
        logic to produce per-belief covariate/target slices.

        Parameters
        ----------
        df : pd.DataFrame
            The full sensor data (from `load_data_all_beliefs`), with columns
            [event_start, belief_time, ...].
        is_predict_pipeline : bool, default False
            If True, generate splits for all prediction steps in `n_steps_to_predict`.
            If False, only generate one split (used in training).

        Returns
        -------
        past_covariates_list : list[TimeSeries] | None
            Past regressors up to each belief_time, or None if not used.
        future_covariates_list : list[TimeSeries] | None
            Future regressors (realized + forecasted) up to each forecast_end, or None if not used.
        target_list : list[TimeSeries]
            Target series truncated at each belief_time.
        belief_timestamps_list : list[pd.Timestamp]
            The simulated "now" timestamps when forecasts are issued, used to as the forecasts belief_time when saving to db.

        Notes
        -----
        The detailed semantics of how past/future covariates and targets
        are constructed for each split are documented in `_generate_splits`.

        The given data is what the first split may use.
        If the pipeline was told to use only beliefs recorded before some time, that time moves along with each later split,
        whose data is therefore loaded anew: a value corrected later on may differ from one split to the next.
        """
        logging.debug("Splitting data target and covariates.")
        is_autoregressive = not (self.past or self.future or self.annotation_regressors)

        def _select_inputs(
            data: pd.DataFrame,
        ) -> tuple[pd.DataFrame | None, pd.DataFrame | None, pd.DataFrame]:
            """Select the past regressors, the future regressors and the target from the loaded data."""
            y = data[["event_start", "belief_time", self.target]].copy()
            if is_autoregressive:
                return None, None, y
            X_past_regressors_df = (
                self._regressor_frame(data, self.past_regressors)
                if self.past_regressors
                else None
            )
            X_future_regressors_df = (
                self._regressor_frame(
                    data, self.future_regressors, self.annotation_regressor_names
                )
                if self.future or self.annotation_regressors
                else None
            )
            return (
                X_past_regressors_df,
                X_future_regressors_df,
                y.dropna().reset_index(drop=True),
            )

        def _generate_splits(
            X_past_regressors_df: pd.DataFrame | None,
            X_future_regressors_df: pd.DataFrame | None,
            y: pd.DataFrame,
        ):
            """
            Generate past covariates, future covariates, and target series
            for multiple simulated prediction times ("belief times").

            For each simulated belief_time:
            - Past covariates contain realized regressor data up to `target_end`
            (just before the predictions start).
            - Future covariates include realized data up to `target_end`
            and forecasts extending up to `forecast_end` (`target_end + max_forecast_horizon`).
            - Target series (y) contain realized target values up to `target_end`
            (the last event_start available for making forecasts).
            - belief_time is the timestamp representing "when the forecast
            would have been made." It coincides with the belief_time
            of `target_end` — i.e., the last belief_time seen.

            This function loops through `n_steps_to_predict` (if this class is used by the predict pipeline),
            creating a sliding window of inputs for each prediction step.

            Parameters
            ----------
            X_past_regressors_df : pd.DataFrame | None
                Past regressors (realized values before belief_time). None if not used.
            X_future_regressors_df : pd.DataFrame | None
                Future regressors (realized + forecasted values). None if not used.
            y : pd.DataFrame
                Target values, indexed by event_start and belief_time.

            Returns
            -------
            past_covariates_list : list[TimeSeries] | None
            future_covariates_list : list[TimeSeries] | None
            target_list : list[TimeSeries]
            belief_timestamps_list : list[pd.Timestamp]
            """

            def _select_latest_per_regressor(
                data: pd.DataFrame,
                regressor_columns: list[str],
            ) -> pd.DataFrame:
                """Select latest non-null values per event and regressor.

                :param data:                Frame with ``event_start``, ``belief_time``,
                                            and regressor columns.
                :param regressor_columns:   Regressor columns to select independently.
                :return:                    Wide frame with one row per ``event_start``
                                            and one selected value per regressor.
                """
                keep = ["event_start", *regressor_columns]
                if data.empty:
                    return data.iloc[0:0][keep].copy()
                selected = (
                    data[["event_start"]]
                    .drop_duplicates()
                    .sort_values("event_start")
                    .reset_index(drop=True)
                )

                for regressor in regressor_columns:
                    regressor_data = data[
                        ["event_start", "belief_time", regressor]
                    ].dropna(subset=[regressor])
                    if regressor_data.empty:
                        selected[regressor] = np.nan
                        continue

                    idx = regressor_data.groupby("event_start")["belief_time"].idxmax()
                    selected_values = regressor_data.loc[
                        idx, ["event_start", regressor]
                    ]
                    selected = selected.merge(
                        selected_values,
                        on="event_start",
                        how="left",
                    )

                return selected[keep]

            target_sensor_resolution = self.target_sensor.event_resolution

            # target_start is the timestamp of the event_start of the first event in realizations
            target_start = pd.to_datetime(
                self.event_starts_after, utc=True
            ).tz_localize(None)

            # target_end is the timestamp of the last event_start of realized data
            # belief_time in this module is the belief_time of the last realization to be used for forecasting at each prediction step.
            if self.predict_start:
                first_target_end = pd.to_datetime(
                    self.predict_start - self.target_sensor.event_resolution,
                    utc=True,
                ).tz_localize(None)
                first_belief_time = pd.to_datetime(
                    self.predict_start, utc=True
                ).tz_localize(None)
            else:
                first_target_end = pd.to_datetime(
                    self.event_ends_before - self.target_sensor.event_resolution,
                    utc=True,
                ).tz_localize(None)
                first_belief_time = pd.to_datetime(
                    self.event_ends_before, utc=True
                ).tz_localize(None)
            if self.regressors_known_until:
                first_belief_time = pd.to_datetime(
                    self.regressors_known_until, utc=True
                ).tz_localize(None)

            # The forecast window ends at target_end + max_forecast_horizon (+ 1 resolution).
            first_forecast_end = (
                first_target_end
                + pd.Timedelta(hours=self.max_forecast_horizon_in_hours)
                + self.target_sensor.event_resolution
            )
            # Ensure the forecast_end is in UTC and has no timezone info
            first_forecast_end = pd.to_datetime(
                first_forecast_end, utc=True
            ).tz_localize(None)

            # Initialize save_belief_time for the first iteration if it's specified
            if self.save_belief_time:
                first_save_belief_time = pd.to_datetime(
                    self.save_belief_time, utc=True
                ).tz_localize(None)

            def _without_belief_times(y_: pd.DataFrame) -> pd.DataFrame:
                return (
                    y_.drop(columns=["belief_time"])
                    .sort_values("event_start")
                    .reset_index(drop=True)
                )

            y_clean = _without_belief_times(y)

            # Helper function: fast closed-interval slice by event_start
            def _slice_closed(
                df_: pd.DataFrame, start_ts: pd.Timestamp, end_ts: pd.Timestamp
            ) -> pd.DataFrame:
                if df_ is None or df_.empty:
                    return df_.iloc[0:0].copy() if df_ is not None else None

                # Ensure datetime dtype, then search the datetime64 values directly.
                # (Series.view is deprecated in pandas 2.2, and the int64 detour is unneeded.)
                es = pd.to_datetime(df_["event_start"], errors="coerce")
                a = es.to_numpy(dtype="datetime64[ns]")

                lo = np.searchsorted(a, np.datetime64(start_ts, "ns"), side="left")
                hi = np.searchsorted(
                    a, np.datetime64(end_ts, "ns"), side="right"
                )  # inclusive end

                # Slice original rows by positional indices
                out = df_.iloc[lo:hi].copy()
                # (Optional) keep the coerced datetime back on the slice to avoid re-parsing later
                if not out.empty:
                    # NB assign the column as a whole, rather than with .loc[:, col],
                    # which would try to set values into the existing column's dtype.
                    out["event_start"] = es.iloc[lo:hi].to_numpy()
                return out

            def _latest_known_per_regressor(
                df_: pd.DataFrame,
                regressor_columns: list[str],
                forecast_belief_time: pd.Timestamp,
                realized_only: bool = False,
                fall_back_to_forecast: bool = False,
            ) -> pd.DataFrame:
                """Select latest regressor values known at forecast belief time.

                :param realized_only:           Keep only beliefs that are realized, as their sensor's knowledge horizon defines it.
                :param fall_back_to_forecast:   With ``realized_only``, also keep unrealized beliefs (forecasts) for events without any realized belief
                                                (without ``realized_only``, all beliefs are kept anyway).
                                                Some regressor sensors only ever record forecasts (e.g. weather forecasts),
                                                and would otherwise yield no values at all.
                                                For market data such as day-ahead prices, the proper fix is to set the sensor's knowledge horizon to the gate closure (e.g. ``x_days_ago_at_y_oclock`` with x=1 and y=12),
                                                under which the prices recorded after it already count as realized;
                                                this fall-back is the safety net for sensors without such a knowledge horizon.
                                                Note that a belief recorded at or after gate closure counts as realized whatever its source type,
                                                so a forecast recorded between gate closure and publication stands in as realized,
                                                until the published price is recorded (the latest known belief per event wins).
                """
                keep = ["event_start", *regressor_columns]
                if df_.empty:
                    return df_.iloc[0:0][keep].copy()

                known = df_.loc[df_["belief_time"] <= forecast_belief_time].copy()
                if realized_only:
                    for column in regressor_columns:
                        realized = known[_realized_column(column)].astype(bool)
                        if fall_back_to_forecast:
                            # Events with a realized value keep only their realized beliefs;
                            # events without one keep their forecasts.
                            realized_events = known.loc[
                                realized & known[column].notna(), "event_start"
                            ]
                            realized = realized | ~known["event_start"].isin(
                                realized_events
                            )
                        known[column] = known[column].where(realized)
                    if regressor_columns:
                        known = known.dropna(subset=regressor_columns, how="all")
                if known.empty:
                    return df_.iloc[0:0][keep].copy()

                return _select_latest_per_regressor(known, regressor_columns)

            def _overlay_annotations(
                future_df: pd.DataFrame,
                source_df: pd.DataFrame,
                forecast_belief_time: pd.Timestamp,
                start_ts: pd.Timestamp,
                end_ts: pd.Timestamp,
            ) -> pd.DataFrame:
                """Add annotation regressor columns, as known at the forecast belief time.

                Annotation regressors span the whole forecast window, including horizons
                for which no sensor regressor has a belief yet, so this also extends the
                frame's event starts where needed.
                """
                index = pd.Index(future_df["event_start"], name="event_start")
                for col in self.annotation_regressor_names:
                    loaded = self._annotation_values.get(col)
                    if loaded is not None:
                        covered = loaded.index[
                            (loaded.index >= start_ts) & (loaded.index <= end_ts)
                        ]
                        index = index.union(pd.Index(covered, name="event_start"))

                out = (
                    future_df.set_index("event_start")
                    .reindex(index)
                    .rename_axis("event_start")
                    .reset_index()
                )

                for col in self.annotation_regressor_names:
                    values = self._annotation_values_known_at(
                        col, out["event_start"], forecast_belief_time
                    )
                    if values is None:
                        # Not loaded from the database (e.g. a caller-supplied frame).
                        # With no belief time to filter on, the values are taken as
                        # always known, consistent with how NULL belief times are read.
                        if col in source_df.columns:
                            fallback = (
                                source_df[["event_start", col]]
                                .dropna(subset=[col])
                                .drop_duplicates("event_start", keep="last")
                                .set_index("event_start")[col]
                            )
                            values = out["event_start"].map(fallback)
                        else:
                            continue
                    out[col] = values.to_numpy()

                return out.sort_values("event_start").reset_index(drop=True)

            def _past_regressor_delays(
                past_slice: pd.DataFrame, target_end: pd.Timestamp
            ) -> dict[str, pd.Timedelta]:
                """How long before the predictions start each past regressor's last known value ends.

                For example, a load regressor published 2 hours after the fact, in a price forecast made at 16:00 for the day after tomorrow,
                ends about 34 hours before the predictions start.
                Delays are whole multiples of the target's resolution, and zero for a regressor known up to ``target_end``.
                """
                delays = {}
                for sensor, column in zip(self.past, self.past_regressors):
                    known = past_slice.loc[past_slice[column].notna(), "event_start"]
                    if known.empty:
                        delays[column] = pd.Timedelta(0)
                        continue
                    # A reading covers its own sensor's resolution, which can be coarser than the target's.
                    resolution = typical_length(
                        getattr(sensor, "event_resolution", target_sensor_resolution)
                    )
                    last_covered = known.max() + max(
                        resolution - target_sensor_resolution, pd.Timedelta(0)
                    )
                    delays[column] = max(
                        (target_end - last_covered)
                        // target_sensor_resolution
                        * target_sensor_resolution,
                        pd.Timedelta(0),
                    )
                return delays

            def _delay_past_regressors(
                past_slice: pd.DataFrame, delays: dict[str, pd.Timedelta]
            ) -> pd.DataFrame:
                """Shift each past regressor later by its delay, so that its last known value lands at ``target_end``.

                Without this shift, the gap between a regressor's last known value and the predictions' start was filled with that value held flat,
                so the lags a model reads right before its predictions were made up (#3013).
                With it, a lag of one step means the latest known value, in training as well as in prediction,
                because both compute the delays at their first split, from beliefs known at the same time.
                """
                if not any(delays.values()):
                    return past_slice
                columns = []
                for column in self.past_regressors:
                    values = past_slice.set_index("event_start")[column].dropna()
                    values.index = values.index + delays[column]
                    columns.append(values)
                shifted = pd.concat(columns, axis=1).sort_index()
                shifted.index.name = "event_start"
                return shifted.reset_index()

            target_list = []
            past_covariates_list = []
            future_covariates_list = []
            belief_timestamps_list = []
            past_delays: dict[str, pd.Timedelta] = {}

            # Number of prediction iterations: all steps if predict pipeline, else just 1 (training)
            end_for_loop = self.n_steps_to_predict if is_predict_pipeline else 1

            # Loop through each simulated forecast step and increase the belief_time and target_end by 1 target sensor resolution
            for index_offset in range(0, end_for_loop, self.forecast_frequency):

                # Move belief_time and target_end forward one resolution per step
                delta = pd.Timedelta(
                    seconds=index_offset * target_sensor_resolution.total_seconds()
                )
                belief_time = first_belief_time + delta
                if self.beliefs_before is not None and index_offset > 0:
                    # Let this viewpoint use what was recorded since the previous one
                    X_past_regressors_df, X_future_regressors_df, y = _select_inputs(
                        self.load_data_all_beliefs(
                            beliefs_before=pd.Timestamp(self.beliefs_before) + delta
                        )
                    )
                    y_clean = _without_belief_times(y)

                # Update the save belief time for the next forecasting cycle:
                # - if no self.save_belief_time date exists, set the current belief_time
                save_belief_time = (
                    first_save_belief_time + delta
                    if self.save_belief_time
                    else belief_time
                )
                target_end = first_target_end + delta
                forecast_end = first_forecast_end + delta

                # Target split
                y_slice_df = _slice_closed(y_clean, target_start, target_end)
                y_split = self.detect_and_fill_missing_values(
                    df=y_slice_df,
                    sensors=[self.target_sensor],
                    sensor_names=[self.target],
                    start=target_start,
                    end=target_end,
                    fill_gaps=self.fill_target_gaps,
                )

                # Past covariates split
                if X_past_regressors_df is not None:
                    past_known = _latest_known_per_regressor(
                        X_past_regressors_df,
                        self.past_regressors,
                        belief_time,
                        realized_only=True,
                    )
                    past_slice = _slice_closed(past_known, target_start, target_end)
                    # A model that reads missing values gets a past regressor's values only up to its last known one;
                    # other models get it shifted, so that its last known value lines up with the predictions' start (#3013).
                    if self.fill_target_gaps:
                        if index_offset == 0:
                            past_delays = _past_regressor_delays(past_slice, target_end)
                        past_slice = _slice_closed(
                            _delay_past_regressors(past_slice, past_delays),
                            target_start,
                            target_end,
                        )
                    past_covariates = self.detect_and_fill_missing_values(
                        df=past_slice,
                        sensors=self.past,
                        sensor_names=self.past_regressors,
                        start=target_start,
                        end=target_end,
                        interpolate_kwargs=(
                            None if self.fill_target_gaps else {"limit_area": "inside"}
                        ),
                    )
                else:
                    past_covariates = None

                # Future covariates (realized up to target_end + forecasts up to forecast_end) split
                if X_future_regressors_df is not None:
                    # Annotation regressors are not split into realized-versus-forecast rows.
                    # A holiday calendar is never "realized" after the fact,
                    # so the knowledge-horizon test that picks realized sensor values would hide it from the training window entirely.
                    # Its visibility is governed solely by its own belief time,
                    # applied below once the sensor-based frame has been assembled.
                    # Forecast-only sensors have no realized beliefs (e.g. weather forecasts),
                    # so the training window falls back to their latest forecasts.
                    future_regressor_columns = self.future_regressors
                    future_known = _latest_known_per_regressor(
                        X_future_regressors_df,
                        future_regressor_columns,
                        belief_time,
                        realized_only=True,
                        fall_back_to_forecast=True,
                    )
                    realized_slice = _slice_closed(
                        future_known, target_start, target_end
                    )

                    # beliefs strictly after target_end up to forecast_end,
                    # and ONLY those *available at the current belief_time*:
                    # mostly forecasts, but also beliefs already realized by then, such as day-ahead prices
                    fc_window = X_future_regressors_df.loc[
                        (X_future_regressors_df["event_start"] > target_end)
                        & (X_future_regressors_df["event_start"] <= forecast_end)
                        & (X_future_regressors_df["belief_time"] <= belief_time)
                    ].copy()

                    # For each future event_start, pick the latest forecast belief known
                    # at the simulated forecast belief time.
                    forecast_slice = _latest_known_per_regressor(
                        fc_window,
                        future_regressor_columns,
                        belief_time,
                        realized_only=False,
                    )

                    future_df = (
                        pd.concat([realized_slice, forecast_slice], ignore_index=True)
                        .drop_duplicates(subset=["event_start"])
                        .sort_values("event_start")
                        .reset_index(drop=True)
                    )

                    if self.annotation_regressor_names:
                        future_df = _overlay_annotations(
                            future_df,
                            X_future_regressors_df,
                            belief_time,
                            target_start,
                            forecast_end,
                        )

                    future_covariates = self.detect_and_fill_missing_values(
                        df=future_df,
                        sensors=self.future + self.annotation_regressor_proxies,
                        sensor_names=self.future_regressors
                        + self.annotation_regressor_names,
                        start=target_start,
                        end=forecast_end + self.target_sensor.event_resolution,
                    )

                else:
                    future_covariates = None

                target_list.append(y_split)
                past_covariates_list.append(past_covariates)
                future_covariates_list.append(future_covariates)
                belief_timestamps_list.append(save_belief_time)

            future_covariates_list = (
                future_covariates_list
                if future_covariates_list[0] is not None
                else None
            )
            past_covariates_list = (
                past_covariates_list if past_covariates_list[0] is not None else None
            )

            return (
                past_covariates_list,
                future_covariates_list,
                target_list,
                belief_timestamps_list,
            )

        if is_autoregressive:
            logging.info("Using autoregressive forecasting.")

        (
            past_covariates_list,
            future_covariates_list,
            target_list,
            belief_timestamps_list,
        ) = _generate_splits(*_select_inputs(df))

        return (
            past_covariates_list,
            future_covariates_list,
            target_list,
            belief_timestamps_list,
        )

    def detect_and_fill_missing_values(
        self,
        df: pd.DataFrame,
        sensors: list[Sensor],
        sensor_names: list[str],
        start: datetime,
        end: datetime,
        interpolate_kwargs: dict = None,
        fill: float = 0.0,
        fill_gaps: bool = True,
    ) -> TimeSeries:
        """
        Detects and fills missing values in a time series.

        A reading of a sensor with a coarser resolution than the target's is spread over the rows it covers:
        repeated, or smoothed if the sensor's attributes ask for that (see `should_smooth`).
        This method then interpolates missing values in the time series using the `pd.DataFrame.interpolate()` method.

        Parameters:
        - df (pd.DataFrame): The input dataframe containing time series data with a "time" column.
        - sensors (list[Sensor]): The list of sensors (used for logging).
        - start (datetime): The desired start time of the time series.
        - end (datetime): The desired end time of the time series.
        - interpolate_kwargs (dict, optional): Additional keyword arguments passed to `pd.Series.interpolate()`.
        - fill (float): value used to fill gaps in case there is no data at all.
        - fill_gaps (bool): whether to fill gaps at all; if not, they are left as NaN, though their share is still checked against the missing threshold.
        Returns:
        - TimeSeries: The time series with missing values filled.

        Raises:
        - NotEnoughDataException: If the input dataframe is empty or otherwise does not have enough data.
        - logging.warning: If missing values are detected and filled using `pd.DataFrame.interpolate()`.
        """
        dfs = []

        for sensor, sensor_name in zip(sensors, sensor_names):

            # check missing data before filling
            if sensor_name in df.columns:
                n_missing = df[sensor_name].isna().sum()
                total = len(df)
                missing_fraction = n_missing / total if total > 0 else 1.0

                if missing_fraction > self.missing_threshold:
                    raise NotEnoughDataException(
                        f"Sensor {sensor_name} has {missing_fraction * 100:.1f}% missing values "
                        f"which exceeds the allowed threshold of {self.missing_threshold * 100:.1f}%"
                    )

            constant_fill = None
            if df.empty:
                last_event_start = end - pd.Timedelta(
                    hours=typical_length(sensor.event_resolution).total_seconds() / 3600
                )
                new_row_start = pd.DataFrame(
                    {"event_start": [start], sensor_name: [None]}
                )
                new_row_end = pd.DataFrame(
                    {"event_start": [last_event_start], sensor_name: [None]}
                )
                df = pd.concat([new_row_start, df, new_row_end], ignore_index=True)

                logging.debug(
                    f"Sensor {sensor_name} has no data from {start} to {end}. Filling with {fill}."
                )
                constant_fill = float(fill)

            # Keep only this sensor's own column, so each pass contributes exactly one component.
            # Copying the whole frame would stack every sensor's column once per sensor,
            # handing the model each regressor several times over.
            if sensor_name in df.columns:
                data = df[["event_start", sensor_name]].copy()
            else:
                data = df[["event_start"]].copy()
                data[sensor_name] = np.nan

            # Convert start & end to naive UTC
            start = start.tz_localize(None)
            end = end.tz_localize(None)

            data_darts = self._fill_missing_values(
                data,
                sensor,
                sensor_name,
                start,
                end,
                constant_fill,
                interpolate_kwargs,
                fill_gaps=fill_gaps,
            )

            data_darts = _bound_input_series(data_darts, sensor)

            dfs.append(data_darts)

        if len(dfs) == 1:
            data_darts = dfs[0]
        else:
            data_darts = reduce(
                lambda left, right: left.stack(right),
                dfs,
            )
        return data_darts

    def _fill_missing_values(
        self,
        data: pd.DataFrame,
        sensor: Sensor,
        sensor_name: str,
        start: pd.Timestamp,
        end: pd.Timestamp,
        constant_fill: float | None,
        interpolate_kwargs: dict | None,
        fill_gaps: bool = True,
    ) -> TimeSeries:
        """Pad one sensor's column to the expected window, check its share of missing rows and fill its gaps.

        Works in pandas and numpy, and converts to a Darts ``TimeSeries`` only at the end,
        because converting to Darts and back is most of the cost of preparing the inputs of a forecast step.
        Spreads each reading over the rows its sensor's resolution spans, and fills the remaining gaps the way Darts' ``MissingValuesFiller`` does.

        :param data:                Frame with the columns "event_start" (naive UTC) and ``sensor_name``.
        :param start:               Naive UTC start of the expected window.
        :param end:                 Naive UTC end of the expected window.
        :param constant_fill:       Value to fill all gaps with, or None to interpolate.
        :param interpolate_kwargs:  Keyword arguments for ``pd.Series.interpolate()`` when interpolating.
        :param fill_gaps:           Whether to fill the gaps at all, or to leave them as NaN.
        :raises ValueError:             If the "event_start" column contains missing timestamps.
        :raises NotEnoughDataException: If the fraction of missing rows exceeds the threshold.
        """
        if data["event_start"].isna().any():
            raise ValueError(
                f"Data for sensor {sensor_name} contains missing event starts (NaT), so its gaps cannot be filled."
            )

        # Drop duplicate event_starts (keep first)
        column = data[sensor_name].astype(float)
        column.index = pd.DatetimeIndex(data["event_start"])
        if n_extra_points := int(column.index.duplicated().sum()):
            logging.debug(
                f"Data for sensor {sensor_name} contains multiple beliefs about a single event. "
                f"Dropping {n_extra_points} beliefs with duplicate event starts."
            )
            column = column[~column.index.duplicated()]
        column = column.sort_index()

        # The expected window is padded to the data's own range, where that reaches further
        resolution = self.target_sensor.event_resolution
        first = min(start, column.index[0]) if len(column) else start
        last = max(end, column.index[-1]) if len(column) else end
        index = pd.date_range(first, last, freq=resolution)
        values = column.reindex(index).to_numpy()
        # A reading covers the rows its sensor's resolution spans, so an hourly regressor's reading covers four 15-minute rows,
        # and an instantaneous one covers just its own row.
        rows_per_reading = max(1, typical_length(sensor.event_resolution) // resolution)
        if rows_per_reading > 1:
            if should_smooth(sensor):
                values = smooth_averages(values, rows_per_reading)
            else:
                values = pd.Series(values).ffill(limit=rows_per_reading - 1).to_numpy()
        is_missing = np.isnan(values)

        # Runs of consecutive missing rows are gaps
        edges = np.diff(np.concatenate(([0], is_missing.view(np.int8), [0])))
        gap_starts = np.flatnonzero(edges == 1)
        gap_ends = np.flatnonzero(edges == -1) - 1
        # Count, at the target resolution, the window's rows that no reading covers
        in_window = (index >= start) & (index <= end)
        total_missing = int((is_missing & in_window).sum())

        # Total expected rows in full dataset
        total_expected = int((end - start) / resolution) + 1

        # Fraction of missing rows
        missing_rows_fraction = total_missing / total_expected

        if missing_rows_fraction > self.missing_threshold:
            raise NotEnoughDataException(
                f"Sensor {sensor_name} has {missing_rows_fraction * 100:.1f}% missing values "
                f"which exceeds the allowed threshold of {self.missing_threshold * 100:.1f}%"
            )
        if len(gap_starts) and fill_gaps:
            if constant_fill is not None:
                values = np.where(is_missing, constant_fill, values)
            else:
                values = (
                    pd.Series(values, index=index)
                    .interpolate(
                        **{"limit_direction": "both", **(interpolate_kwargs or {})}
                    )
                    .to_numpy(dtype=float)
                )
            if logging.getLogger().isEnabledFor(logging.DEBUG):
                gap_table = pd.DataFrame(
                    {
                        "gap_start": index[gap_starts],
                        "gap_end": index[gap_ends],
                        "gap_size": gap_ends - gap_starts + 1,
                    }
                )
                logging.debug(
                    f"Sensor {sensor_name} has gaps:\n{gap_table.to_string()}\n"
                    "These were filled using `pd.DataFrame.interpolate()`."
                )

        return TimeSeries.from_times_and_values(
            times=index,
            values=values.reshape(-1, 1),
            freq=resolution,
            columns=[sensor_name],
        )
