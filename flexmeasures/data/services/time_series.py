from __future__ import annotations

from typing import Any
from datetime import timedelta

from flask import current_app
import numpy as np
import pandas as pd
from sqlalchemy import select
import timely_beliefs as tb

from flexmeasures.data.queries.utils import simplify_index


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
        unique_source_ids.extend(bdf.lineage.sources)
        if not bdf.lineage.unique_beliefs_per_event_per_source:
            current_app.logger.warning(
                "Not implemented: only aggregation of deterministic uni-source beliefs (1 per event) is properly supported"
            )
        if bdf.lineage.number_of_sources > 1:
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


CANONICAL_INDEX_ORDER = [
    "event_start",
    "belief_time",
    "source",
    "cumulative_probability",
]


def drop_unchanged_beliefs(bdf: tb.BeliefsDataFrame) -> tb.BeliefsDataFrame:
    """Drop beliefs that say the same as the belief right before them, from the same source.

    An unchanged belief is kept after all if, about its event, a source of the same family recorded the belief right before it,
    so that it is on top again (see `_is_back_on_top_of_its_family`).
    The comparison within each source is `_drop_unchanged_beliefs_per_source`.
    """
    if bdf.empty:
        return bdf
    # The comparison within each source returns its rows indexed by belief time, in the canonical level order, so the rows are matched in that form.
    bdf = bdf.convert_index_from_belief_horizon_to_time().reorder_levels(
        CANONICAL_INDEX_ORDER
    )
    kept = _drop_unchanged_beliefs_per_source(bdf)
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


def _drop_unchanged_beliefs_per_source(
    bdf: tb.BeliefsDataFrame,
) -> tb.BeliefsDataFrame:
    """Drop beliefs that say the same as the belief right before them.

    A belief is unchanged if the belief right before it, about the same event and from the same source,
    gives the same value for each cumulative probability.
    "Right before" is in belief-time order, among the beliefs already stored and the ones being saved together,
    so a value that changes and changes back is kept, also when the whole change arrives in one save.
    Of a run of equal beliefs, the earliest is kept, so a value is known from the moment it was first believed.

    Quite useful function to prevent cluttering up your database with beliefs that remain unchanged over time,
    and to prevent duplicate key violations when re-running forecasters or reporters with identical data.
    """
    if bdf.empty:
        return bdf
    # Save the oldest ex-post beliefs explicitly, even if they do not deviate from the most recent ex-ante beliefs
    ex_ante_bdf = bdf[bdf.belief_horizons > timedelta(0)]
    ex_post_bdf = bdf[bdf.belief_horizons <= timedelta(0)]
    if not ex_ante_bdf.empty and not ex_post_bdf.empty:
        # We treat each part separately to avoid that ex-post knowledge would be lost
        ex_ante_bdf = _drop_unchanged_beliefs_per_source(ex_ante_bdf)
        ex_post_bdf = _drop_unchanged_beliefs_per_source(ex_post_bdf)
        return pd.concat([ex_ante_bdf, ex_post_bdf])

    # Look up the stored beliefs of the same kind and from the same sources, so that each new belief can be compared with the one right before it.
    source_ids = [source.id for source in bdf.lineage.sources if source.id is not None]
    if not source_ids:
        # Sources without an ID were not flushed yet, so nothing stored can be theirs.
        return _drop_unchanged_beliefs_compared_to_db(bdf, bdf_db=None)
    if bdf.belief_horizons[0] > timedelta(0):
        # Look up only ex-ante beliefs (horizon > 0)
        kwargs = dict(horizons_at_least=timedelta(0))
    else:
        # Look up only ex-post beliefs (horizon <= 0)
        kwargs = dict(horizons_at_most=timedelta(0))
    bdf_db = bdf.sensor.search_beliefs(
        event_starts_after=bdf.event_starts.min(),
        event_ends_before=bdf.event_ends.max(),
        source=source_ids,
        most_recent_beliefs_only=False,  # all beliefs
        # each new belief is compared with its own source's, so no source may hide another of its family here, as a complete aggregate would hide a partial one
        use_latest_version_per_event=False,
        **kwargs,
    )
    return _drop_unchanged_beliefs_compared_to_db(bdf, bdf_db=bdf_db)


def _drop_unchanged_beliefs_compared_to_db(
    bdf: tb.BeliefsDataFrame,
    bdf_db: tb.BeliefsDataFrame | None,
) -> tb.BeliefsDataFrame:
    """Drop the beliefs in bdf that say the same as the belief right before them, among the beliefs in bdf and bdf_db together.

    Assumes either all ex-ante beliefs or all ex-post beliefs.
    Beliefs are compared whole: a probabilistic belief is unchanged only if every one of its cumulative probabilities has the same value,
    and if any of them changed, the whole belief is kept, not just the parts that changed.

    Three cases are handled:

    1. **Unchanged belief** — the belief right before it says the same, whether that belief is stored or arrives in the same save:
       the candidate is dropped to avoid cluttering the database with redundant history.
    2. **Exact duplicate** — a belief with the exact same belief time is already stored with the same value:
       a stored belief counts as coming right before a new one at the same belief time,
       so the candidate is dropped, which prevents duplicate key violations when re-running forecasters or reporters with identical data.
       A different value at the same belief time is kept, leaving it to the caller to replace or refuse the stored one.
    3. **Repeated row** — the same row occurs more than once in bdf, as when overlapping chunks are concatenated:
       it is kept once, since its copies would otherwise fail the save on the unique constraint.

    Sources are compared by ID rather than by object identity:
    the candidates may have been deserialized from an RQ job queue (pickled in a different process),
    so their DataSource objects are detached and are not identical to the freshly loaded ones in bdf_db, even when they represent the same row.

    It is preferable to call the public function drop_unchanged_beliefs instead.
    """
    if bdf.empty:
        return bdf
    bdf = bdf.convert_index_from_belief_horizon_to_time().reorder_levels(
        CANONICAL_INDEX_ORDER
    )
    # One numbering of the rows, and of their sources, serves both the comparison and the selection at the end.
    rows = _belief_keys_per_row(bdf)
    repeated = rows.duplicated().to_numpy()
    new = _beliefs_as_distributions(rows[~repeated])
    if bdf_db is not None and not bdf_db.empty:
        stored = _beliefs_as_distributions(
            _belief_keys_per_row(bdf_db.convert_index_from_belief_horizon_to_time())
        )
        # Only the events and sources being saved matter.
        stored = stored[
            stored["event_start"].isin(new["event_start"])
            & stored["source_id"].isin(new["source_id"])
        ]
    else:
        stored = new.iloc[0:0]

    # Line up all beliefs about each event from each source in belief-time order,
    # with a stored belief coming right before a new one at the same belief time.
    sequence = pd.concat(
        [stored.assign(is_new=False), new.assign(is_new=True)], ignore_index=True
    ).sort_values(["event_start", "source_id", "belief_time", "is_new"])
    previous = sequence.groupby(["event_start", "source_id"], sort=False)[
        "distribution"
    ].shift()
    unchanged = sequence["distribution"] == previous
    kept = sequence[sequence["is_new"] & ~unchanged]

    # Keep every row of each kept belief, once, selecting rows of the original frame so that its metadata stays intact.
    belief_keys = ["event_start", "source_id", "belief_time"]
    is_kept = pd.MultiIndex.from_frame(rows[belief_keys]).isin(
        pd.MultiIndex.from_frame(kept[belief_keys])
    )
    return bdf[is_kept & ~repeated]


def _source_keys(index: pd.MultiIndex) -> np.ndarray:
    """The ID of each row's source, or a negative number unique to each source that has no ID yet.

    Each distinct source is looked up once, and its key is spread over its rows through the index's codes.
    A source that was not flushed yet has no ID, so it matches no stored belief,
    and two such sources in one save must not be taken for one and the same source.
    """
    level = index.names.index("source")
    keys = []
    unsaved = 0
    for source in index.levels[level]:
        if source.id is None:
            unsaved += 1
            keys.append(-unsaved)
        else:
            keys.append(source.id)
    return np.asarray(keys, dtype="int64")[index.codes[level]]


def _belief_keys_per_row(bdf: tb.BeliefsDataFrame) -> pd.DataFrame:
    """The event start, source key, belief time, cumulative probability and value of each row, in the frame's row order.

    Expects a frame indexed by belief time.
    Times are given in UTC, so that keys from frames in different time zones line up:
    a time in the hour that a clock change repeats equals its UTC instant but hashes differently (PEP 495 leaves fold out of the hash),
    so a column mixing time zones does not match such a belief to itself.
    """
    return pd.DataFrame(
        {
            "event_start": bdf.index.get_level_values("event_start").tz_convert("UTC"),
            "source_id": _source_keys(bdf.index),
            "belief_time": bdf.index.get_level_values("belief_time").tz_convert("UTC"),
            "cumulative_probability": bdf.index.get_level_values(
                "cumulative_probability"
            ),
            "event_value": bdf["event_value"].to_numpy(),
        }
    )


def _beliefs_as_distributions(rows: pd.DataFrame) -> pd.DataFrame:
    """One row per belief, holding its whole distribution as a tuple of (cumulative probability, value) pairs.

    Takes the rows of a frame as `_belief_keys_per_row` describes them.
    """
    rows = rows.sort_values(
        ["event_start", "source_id", "belief_time", "cumulative_probability"]
    )
    belief_keys = ["event_start", "source_id", "belief_time"]
    # A missing value repeats a missing value, as it always did, so NaN is replaced by None, which equals itself.
    values = rows["event_value"].astype(object).where(rows["event_value"].notna(), None)
    if not rows.duplicated(belief_keys).any():
        # Deterministic beliefs (one row each) are by far the most common, and need no grouping.
        # Each is still wrapped as a tuple of pairs, so that it compares equal to the same belief from the grouped path below.
        rows["distribution"] = [
            ((probability, value),)
            for probability, value in zip(rows["cumulative_probability"], values)
        ]
        return rows[belief_keys + ["distribution"]].reset_index(drop=True)
    rows["pair"] = list(zip(rows["cumulative_probability"], values))
    return (
        rows.groupby(belief_keys, sort=False)["pair"]
        .agg(tuple)
        .rename("distribution")
        .reset_index()
    )


def _is_back_on_top_of_its_family(
    bdf: tb.BeliefsDataFrame, is_unchanged: np.ndarray
) -> np.ndarray:
    """Which unchanged beliefs follow a belief from another source of their family, about the same event.

    A data generator that keeps its config on its data source records under a new source whenever its config changes,
    and those sources form one family (same name, type and model), between which the most recent belief about an event wins (FlexMeasures issue #3017).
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
    from flexmeasures.data.models.data_sources import DataSource, SensorDataSource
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
        family = db.session.scalars(
            select(DataSource.id)
            .join(SensorDataSource, SensorDataSource.source_id == DataSource.id)
            .where(
                SensorDataSource.sensor_id == bdf.sensor.id,
                DataSource.name == source.name,
                DataSource.type == source.type,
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
