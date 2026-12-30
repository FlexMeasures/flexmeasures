from __future__ import annotations

from datetime import timedelta
from typing import Any

from flask import current_app
import numpy as np
import pandas as pd
from sqlalchemy import select
import timely_beliefs as tb
from timely_beliefs import NominalDuration
import timely_beliefs.beliefs.utils as tb_utils

from flexmeasures.data.queries.utils import simplify_index


def unique_sources(bdf: tb.BeliefsDataFrame) -> list:
    """The sources in the frame, in order of appearance.

    The same sources as `bdf.lineage.sources`, but found by hash.
    Asking the index level itself for its unique values first compares each source with the next one, in Python.
    """
    return list(pd.unique(bdf.index.get_level_values("source").to_numpy()))


def resample_events(
    bdf: tb.BeliefsDataFrame,
    resolution: timedelta | NominalDuration,
    keep_only_most_recent_belief: bool = False,
) -> tb.BeliefsDataFrame:
    """Resample events like `BeliefsDataFrame.resample_events`, without its slow track for deterministic beliefs from several sources.

    That slow track derives a joint probability distribution for each new event, in Python, also if each belief is a single value,
    in which case taking the mean of the values gives the same result.
    When upsampling, it also repeats each belief at every later belief time in the frame, from any source,
    so the number of rows grows with the square of the number of events if each event has a belief time of its own, as measurements do.
    Here, each belief is only split over the new events, as timely-beliefs itself does for beliefs from one source.

    Everything else is left to timely-beliefs: probabilistic beliefs, missing values, instantaneous events and resolutions in calendar units,
    and whatever it has a fast track for.
    """

    def leave_to_timely_beliefs() -> tb.BeliefsDataFrame:
        return bdf.resample_events(
            resolution, keep_only_most_recent_belief=keep_only_most_recent_belief
        )

    from_resolution = bdf.event_resolution
    if (
        bdf.empty
        or not all(
            isinstance(r, timedelta) and r > timedelta(0)
            for r in (from_resolution, resolution)
        )
        or from_resolution == resolution
        or max(from_resolution, resolution) % min(from_resolution, resolution)
        or list(bdf.index.names)
        != ["event_start", "belief_time", "source", "cumulative_probability"]
        or list(bdf.columns) != ["event_value"]
        or bdf["event_value"].isna().any()
        or not bdf.index.is_unique
    ):
        return leave_to_timely_beliefs()
    probabilities = bdf.index.get_level_values("cumulative_probability").to_numpy()
    if (probabilities != probabilities[0]).any():
        return leave_to_timely_beliefs()

    downsampling = resolution > from_resolution
    belief_times = bdf.index.get_level_values("belief_time")
    source_codes, sources = pd.factorize(
        bdf.index.get_level_values("source").to_numpy()
    )
    one_belief_per_event_per_source = not (
        pd.DataFrame(
            {
                "event_start": bdf.index.get_level_values("event_start"),
                "source": source_codes,
            }
        )
        .duplicated()
        .any()
    )
    if one_belief_per_event_per_source:
        has_fast_track = len(sources) == 1 and (
            keep_only_most_recent_belief
            or not downsampling
            or belief_times.nunique() == 1
        )
        if has_fast_track:
            return leave_to_timely_beliefs()
    elif keep_only_most_recent_belief or not downsampling:
        return leave_to_timely_beliefs()

    if downsampling and not keep_only_most_recent_belief:
        # Each new event gets a belief at each belief time, based on what was believed about its sub-events by then.
        aligned = tb_utils.align_belief_times(bdf, np.sort(belief_times.unique()))
        belief_times = aligned.index.get_level_values("belief_time")
        source_codes = pd.Index(sources).get_indexer(
            aligned.index.get_level_values("source")
        )
    else:
        aligned = bdf
    beliefs = pd.DataFrame(
        {
            "event_start": aligned.index.get_level_values("event_start"),
            "belief_time": (
                belief_times.max() if keep_only_most_recent_belief else belief_times
            ),
            "source": source_codes,
            "event_value": aligned["event_value"].to_numpy(),
        }
    )
    if downsampling:
        beliefs = (
            beliefs.assign(first_event_start=beliefs["event_start"])
            .groupby(
                [
                    pd.Grouper(key="event_start", freq=pd.Timedelta(resolution)),
                    "belief_time",
                    "source",
                ]
            )
            # A new event starts with the first event we know of, as in timely-beliefs.
            .agg(
                first_event_start=("first_event_start", "first"),
                event_value=("event_value", "mean"),
            )
            .reset_index(["belief_time", "source"])
            .rename(columns={"first_event_start": "event_start"})
        )
        # The slow track of timely-beliefs describes a joint distribution of one outcome, which thereby has all the probability.
        probability = 1.0
    else:
        factor = from_resolution // resolution
        offsets = np.tile(np.arange(factor), len(beliefs)) * pd.Timedelta(resolution)
        beliefs = beliefs.loc[beliefs.index.repeat(factor)]
        beliefs["event_start"] = beliefs["event_start"] + offsets
        probability = probabilities[0]

    resampled = bdf.iloc[:0].reindex(
        pd.MultiIndex.from_arrays(
            [
                beliefs["event_start"],
                beliefs["belief_time"],
                sources[beliefs["source"]],
                np.full(len(beliefs), probability),
            ],
            names=bdf.index.names,
        )
    )
    resampled["event_value"] = beliefs["event_value"].to_numpy()
    resampled = resampled.sort_index()
    resampled.sensor = bdf.sensor
    resampled.event_resolution = resolution
    return resampled


def aggregate_values(bdf_dict: dict[Any, tb.BeliefsDataFrame]) -> tb.BeliefsDataFrame:
    # todo: test this function rigorously, e.g. with empty bdfs in bdf_dict
    # todo: consider 1 bdf with beliefs from source A, plus 1 bdf with beliefs from source B -> 1 bdf with sources A+B
    # todo: consider 1 bdf with beliefs from sources A and B, plus 1 bdf with beliefs from source C. -> 1 bdf with sources A+B and A+C
    # todo: consider 1 bdf with beliefs from sources A and B, plus 1 bdf with beliefs from source C and D. -> 1 bdf with sources A+B, A+C, B+C and B+D
    # Relevant issue: https://github.com/SeitaBV/timely-beliefs/issues/33

    # Nothing to aggregate
    if len(bdf_dict) == 1:
        return list(bdf_dict.values())[0]

    unique_source_ids: list[int] = []
    for bdf in bdf_dict.values():
        sources = unique_sources(bdf)
        unique_source_ids.extend(sources)
        if not bdf.lineage.unique_beliefs_per_event_per_source:
            current_app.logger.warning(
                "Not implemented: only aggregation of deterministic uni-source beliefs (1 per event) is properly supported"
            )
        if len(sources) > 1:
            current_app.logger.warning(
                "Not implemented: aggregating multi-source beliefs about the same sensor."
            )
    if len(set(unique_source_ids)) > 1:
        current_app.logger.warning(
            f"Not implemented: aggregating multi-source beliefs. Source {unique_source_ids[1:]} will be treated as if source {unique_source_ids[0]}"
        )

    data_as_bdf = tb.BeliefsDataFrame()
    for k, v in bdf_dict.items():
        if data_as_bdf.empty:
            data_as_bdf = v.copy()
        elif not v.empty:
            data_as_bdf["event_value"] = data_as_bdf["event_value"].add(
                simplify_index(v.copy())["event_value"],
                fill_value=0,
                level="event_start",
            )  # we only look at the event_start index level and sum up duplicates that level
    return data_as_bdf


def drop_unchanged_beliefs(bdf: tb.BeliefsDataFrame) -> tb.BeliefsDataFrame:
    """Drop beliefs that say the same as the belief right before them.

    A belief is unchanged if the belief right before it, about the same event and from the same source,
    gives the same value for each cumulative probability.
    "Right before" is in belief-time order, among the beliefs already stored and the ones being saved together,
    so a value that changes and changes back is kept, also when the whole change arrives in one save.
    Of a run of equal beliefs, the earliest is kept, so a value is known from the moment it was first believed.
    Ex-ante and ex-post beliefs are compared separately, so the oldest ex-post belief is kept,
    even if it does not deviate from the most recent ex-ante belief.

    Quite useful function to prevent cluttering up your database with beliefs that remain unchanged over time,
    and to prevent duplicate key violations when re-running forecasters or reporters with identical data.

    An unchanged belief is kept after all if, about its event, a source of the same family recorded the belief right before it,
    so that it is on top again (see `_is_back_on_top_of_its_family`).

    The comparison itself lives in timely-beliefs (``timely_beliefs.beliefs.utils.drop_unchanged_beliefs``);
    this function passes it FlexMeasures' belief class and database session, to compare with the stored beliefs.

    :returns: the beliefs that are not unchanged, as rows of the given frame,
              with its index (belief time or belief horizon, and its level order) and in its row order
    """
    # Imported here, as the time series models import this module
    from flexmeasures.data import db
    from flexmeasures.data.models.time_series import TimedBelief

    kept = tb_utils.drop_unchanged_beliefs(
        bdf, timed_belief_class=TimedBelief, session=db.session
    )
    if len(kept) == len(bdf):
        return kept
    # Which rows were kept, counted per index entry, as a save may hold the same belief more than once.
    occurrence = (
        bdf.index.to_frame(index=False)
        .groupby(list(bdf.index.names), dropna=False, sort=False)
        .cumcount()
        .to_numpy()
    )
    times_kept = kept.index.value_counts().reindex(bdf.index, fill_value=0).to_numpy()
    is_kept = occurrence < times_kept
    is_back_on_top = _is_back_on_top_of_its_family(bdf, ~is_kept)
    # A belief is saved once, also when the save holds it more than once.
    is_back_on_top &= ~bdf.index.isin(kept.index) & ~bdf.index.duplicated(keep="first")
    return bdf[is_kept | is_back_on_top]


def _is_back_on_top_of_its_family(
    bdf: tb.BeliefsDataFrame, is_unchanged: np.ndarray
) -> np.ndarray:
    """Which unchanged beliefs follow a belief from another source of their family, about the same event.

    A data generator that keeps its config on its data source records under a new source whenever its config changes,
    and those sources form one family (same name, type and model, where a data generator's source types count as one, see `source_family`),
    between which the most recent belief about an event wins (FlexMeasures issue #3017).
    When a config is used again, its new beliefs may equal the ones its source recorded before,
    while another source of the family recorded something else in between.
    Such a belief is unchanged within its own source, but skipping it would leave the other source's belief on top,
    so it is to be saved after all.
    While a sensor keeps getting data from one source, this never happens, so unchanged beliefs are skipped as before.
    Only the family's sources that ever recorded on this sensor count (see `SensorDataSource`),
    so the stored beliefs are only looked up for a sensor that has had data from another source of the family,
    not whenever the family has a source somewhere else on the server.

    Only stored beliefs are compared with, and belief horizons stand in for belief times,
    which order the beliefs about one event of one sensor in the same way.

    :param bdf:             the beliefs to be saved, all about one sensor
    :param is_unchanged:    which rows of the frame are unchanged within their own source
    :returns:               which rows of the frame are to be saved after all
    """
    from flexmeasures.data import db
    from flexmeasures.data.models.data_sources import (
        DATA_GENERATOR_SOURCE_TYPES,
        DataSource,
        SensorDataSource,
    )
    from flexmeasures.data.models.time_series import TimedBelief

    is_back_on_top = np.zeros(len(bdf), dtype=bool)
    sources = bdf.index.get_level_values("source")
    event_starts = pd.DatetimeIndex(
        bdf.index.get_level_values("event_start")
    ).tz_convert("UTC")
    horizons = pd.TimedeltaIndex(bdf.belief_horizons)
    for source in set(sources[is_unchanged]):
        if source.id is None:
            continue
        # The same grouping as `source_family`, with which the per-event selection chooses between sources.
        if source.type in DATA_GENERATOR_SOURCE_TYPES:
            same_type = DataSource.type.in_(DATA_GENERATOR_SOURCE_TYPES)
        else:
            same_type = DataSource.type == source.type
        family = db.session.scalars(
            select(DataSource.id)
            .join(SensorDataSource, SensorDataSource.source_id == DataSource.id)
            .where(
                SensorDataSource.sensor_id == bdf.sensor.id,
                DataSource.name == source.name,
                same_type,
                DataSource.model.is_not_distinct_from(source.model),
            )
        ).all()
        if len(family) < 2:
            continue
        rows = np.flatnonzero(is_unchanged & (sources == source))
        new = pd.DataFrame(
            {"row": rows, "event_start": event_starts[rows], "horizon": horizons[rows]}
        )
        stored = pd.DataFrame(
            db.session.execute(
                select(
                    TimedBelief.event_start,
                    TimedBelief.belief_horizon,
                    TimedBelief.source_id,
                )
                .where(
                    TimedBelief.sensor_id == bdf.sensor.id,
                    TimedBelief.source_id.in_(family),
                    TimedBelief.event_start >= new["event_start"].min().to_pydatetime(),
                    TimedBelief.event_start <= new["event_start"].max().to_pydatetime(),
                )
                .distinct()
            ).all(),
            columns=["event_start", "belief_horizon", "source_id"],
        )
        if stored.empty:
            continue
        stored["event_start"] = pd.DatetimeIndex(stored["event_start"]).tz_convert(
            "UTC"
        )
        stored["belief_horizon"] = pd.to_timedelta(stored["belief_horizon"])
        pairs = new.merge(stored, on="event_start")
        # A belief its own source already recorded at the same time is a duplicate, which is never saved again.
        duplicates = pairs.loc[
            (pairs["source_id"] == source.id)
            & (pairs["belief_horizon"] == pairs["horizon"]),
            "row",
        ]
        # The belief right before the new one, about the same event; between equal belief times, the highest source id wins, as when choosing between sources.
        before = pairs[pairs["belief_horizon"] > pairs["horizon"]].sort_values(
            ["row", "belief_horizon", "source_id"], ascending=[True, True, False]
        )
        right_before = before.drop_duplicates("row")
        back_on_top = right_before.loc[right_before["source_id"] != source.id, "row"]
        is_back_on_top[back_on_top[~back_on_top.isin(duplicates)].to_numpy()] = True
    return is_back_on_top
