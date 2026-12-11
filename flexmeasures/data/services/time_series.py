from __future__ import annotations

from typing import Any

from flask import current_app
import timely_beliefs as tb
import timely_beliefs.beliefs.utils as tb_utils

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

    The comparison itself lives in timely-beliefs (``timely_beliefs.beliefs.utils.drop_unchanged_beliefs``);
    this function passes it FlexMeasures' belief class and database session, to compare with the stored beliefs.

    :returns: the beliefs that are not unchanged, as rows of the given frame,
              with its index (belief time or belief horizon, and its level order) and in its row order
    """
    # Imported here, as the time series models import this module
    from flexmeasures.data import db
    from flexmeasures.data.models.time_series import TimedBelief

    return tb_utils.drop_unchanged_beliefs(
        bdf, timed_belief_class=TimedBelief, session=db.session
    )
