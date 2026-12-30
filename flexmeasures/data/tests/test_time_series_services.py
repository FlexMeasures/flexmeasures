from datetime import timedelta

import numpy as np
import pandas as pd
import timely_beliefs as tb
from timely_beliefs import BeliefsDataFrame, utils as tb_utils
from timely_beliefs.beliefs.utils import (
    _drop_unchanged_beliefs_compared_to as _drop_unchanged_beliefs_compared_to_db,
)
import pytest
from sqlalchemy.exc import IntegrityError

from flexmeasures.data.utils import save_to_db
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.time_series import TimedBelief
from flexmeasures.data.models.forecasting.utils import data_to_bdf
from flexmeasures.data.services.time_series import (
    drop_unchanged_beliefs,
    resample_events,
)
from flexmeasures.tests.utils import get_test_sensor


def test_drop_unchanged_beliefs(setup_beliefs, db):
    """Trying to save beliefs that are already in the database shouldn't raise an error.

    Even after updating the belief time, we expect to persist only the older belief time.
    """

    # Set a reference for the number of beliefs stored and their belief times
    sensor = get_test_sensor(db)
    bdf = sensor.search_beliefs(most_recent_beliefs_only=False)
    num_beliefs_before = len(bdf)
    belief_times_before = bdf.belief_times

    # See what happens when storing all existing beliefs verbatim
    save_to_db(bdf)

    # Verify that no new beliefs were saved
    bdf = sensor.search_beliefs(most_recent_beliefs_only=False)
    assert len(bdf) == num_beliefs_before

    # See what happens when storing all beliefs with their belief time updated
    bdf = tb_utils.replace_multi_index_level(
        bdf, "belief_time", bdf.belief_times + pd.Timedelta("1h")
    )
    save_to_db(bdf)

    # Verify that no new beliefs were saved
    bdf = sensor.search_beliefs(most_recent_beliefs_only=False)
    assert len(bdf) == num_beliefs_before
    assert list(bdf.belief_times) == list(belief_times_before)


def test_do_not_drop_beliefs_copied_by_another_source(setup_beliefs, db):
    """Trying to copy beliefs from one source to another should double the number of beliefs."""

    # Set a reference for the number of beliefs stored
    sensor = get_test_sensor(db)
    bdf = sensor.search_beliefs(most_recent_beliefs_only=False)
    num_beliefs_before = len(bdf)

    # See what happens when storing all belief with their source updated
    new_source = DataSource(name="Not Seita", type="demo script")
    bdf = tb_utils.replace_multi_index_level(
        bdf, "source", pd.Index([new_source] * num_beliefs_before)
    )
    save_to_db(bdf)

    # Verify that all the new beliefs were added
    bdf = sensor.search_beliefs(most_recent_beliefs_only=False)
    num_beliefs_after = len(bdf)
    assert num_beliefs_after == 2 * num_beliefs_before


def test_do_not_drop_changed_probabilistic_belief(setup_beliefs, db):
    """Trying to save a changed probabilistic belief should result in saving the whole belief.

    For example, given a belief that defines both cp=0.2 and cp=0.5,
    if that belief becomes more certain (e.g. cp=0.3 and cp=0.5),
    we expect to see the full new belief stored, rather than just the cp=0.3 value.
    """

    # Set a reference for the number of beliefs stored
    sensor = get_test_sensor(db)
    bdf = sensor.search_beliefs(source="ENTSO-E", most_recent_beliefs_only=False)
    assert not bdf.empty
    assert (
        bdf.lineage.probabilistic_depth > 1
    ), "Expected probabilistic data for this test"
    num_beliefs_before = len(bdf)

    # See what happens when storing a belief with more certainty one hour later
    old_belief = bdf.loc[
        (
            bdf.index.get_level_values("event_start")
            == pd.Timestamp("2021-03-28 16:00:00+00:00")
        )
        & (
            bdf.index.get_level_values("belief_time")
            == pd.Timestamp("2021-03-27 9:00:00+00:00")
        )
    ]
    new_belief = tb_utils.replace_multi_index_level(
        old_belief, "cumulative_probability", pd.Index([0.3, 0.5])
    )
    new_belief = tb_utils.replace_multi_index_level(
        new_belief, "belief_time", new_belief.belief_times + pd.Timedelta("1h")
    )
    save_to_db(new_belief)

    # Verify that the whole probabilistic belief was added
    bdf = sensor.search_beliefs(source="ENTSO-E", most_recent_beliefs_only=False)
    num_beliefs_after = len(bdf)
    assert num_beliefs_after == num_beliefs_before + len(new_belief)


@pytest.mark.parametrize(
    "sort_descending",
    [
        pytest.param(False, id="ascending_belief_times"),
        pytest.param(True, id="descending_belief_times"),
    ],
)
def test_drop_unchanged_compares_against_latest_prior_belief(
    setup_beliefs, db, sort_descending
):
    """Candidate equal to an older belief should still compare to latest prior,
    regardless of whether the existing DB beliefs are sorted ascending or descending.

    Scenario:
      belief_time_1 (oldest)  → value 2.0
      belief_time_2 (latest prior) → value 1.0
      belief_time_3 (candidate)    → value 2.0  ← must NOT be dropped
    """

    sensor = get_test_sensor(db)
    assert sensor is not None, "Expected a test sensor to exist in the test database"
    # One source per parametrization, as identical sources are refused.
    source = DataSource(
        name=f"Drop unchanged repro source ({'descending' if sort_descending else 'ascending'})",
        type="demo script",
    )
    db.session.add(source)
    db.session.commit()

    event_start = pd.Timestamp("2021-03-28 16:00:00+00:00")
    belief_time_1 = pd.Timestamp("2021-03-27 08:00:00+00:00")  # older value: 2
    belief_time_2 = pd.Timestamp("2021-03-27 09:00:00+00:00")  # latest prior value: 1
    belief_time_3 = pd.Timestamp("2021-03-27 10:00:00+00:00")  # candidate value: 2

    bdf_db = BeliefsDataFrame(
        [
            TimedBelief(
                sensor=sensor,
                source=source,
                event_start=event_start,
                belief_time=belief_time_1,
                event_value=2.0,
            ),
            TimedBelief(
                sensor=sensor,
                source=source,
                event_start=event_start,
                belief_time=belief_time_2,
                event_value=1.0,
            ),
        ]
    )

    if sort_descending:
        bdf_db = bdf_db.sort_index(ascending=False)
        assert list(bdf_db.belief_times) == [
            belief_time_2,
            belief_time_1,
        ], "Pre-condition failed: expected bdf_db to be sorted with newest belief first"

    candidate = BeliefsDataFrame(
        [
            TimedBelief(
                sensor=sensor,
                source=source,
                event_start=event_start,
                belief_time=belief_time_3,
                event_value=2.0,
            )
        ]
    )

    filtered = _drop_unchanged_beliefs_compared_to_db(candidate, bdf_db=bdf_db)
    assert len(filtered) == 1, (
        "Candidate belief (value=2.0) should not be dropped: it differs from the latest "
        "prior belief (value=1.0 at belief_time_2), even though it equals an older belief "
        "(value=2.0 at belief_time_1)"
    )


def test_drop_unchanged_belief_with_multi_event_start_db(setup_beliefs, db):
    """An unchanged belief for event_start T1 must be dropped even when bdf_db also contains
    a belief for a different event_start T2 whose belief_time is more recent.

    Without the ``& (bdf_db.event_starts == event_start)`` filter in
    ``_drop_unchanged_beliefs_compared_to_db``, ``most_recent_bt`` could be taken from T2's
    belief row, causing the T1 candidate to be compared against T2's value rather than T1's,
    and the unchanged candidate would NOT be dropped.
    """
    sensor = get_test_sensor(db)
    source = DataSource(name="Multi-event-start repro source", type="demo script")
    db.session.add(source)
    db.session.commit()

    event_start_1 = pd.Timestamp("2021-03-28 16:00:00+00:00")
    event_start_2 = pd.Timestamp("2021-03-28 17:00:00+00:00")
    belief_time_t1 = pd.Timestamp("2021-03-27 08:00:00+00:00")  # older BT for T1
    belief_time_t2 = pd.Timestamp("2021-03-27 09:00:00+00:00")  # newer BT for T2
    belief_time_candidate = pd.Timestamp("2021-03-27 10:00:00+00:00")  # candidate BT

    # bdf_db has beliefs for both event_starts; T2 has the more recent belief_time
    bdf_db = BeliefsDataFrame(
        [
            TimedBelief(
                sensor=sensor,
                source=source,
                event_start=event_start_1,
                belief_time=belief_time_t1,
                event_value=42.0,
            ),
            TimedBelief(
                sensor=sensor,
                source=source,
                event_start=event_start_2,
                belief_time=belief_time_t2,
                event_value=99.0,
            ),
        ]
    )

    # Candidate for T1 with the same value as the existing T1 belief → should be dropped
    candidate = BeliefsDataFrame(
        [
            TimedBelief(
                sensor=sensor,
                source=source,
                event_start=event_start_1,
                belief_time=belief_time_candidate,
                event_value=42.0,
            )
        ]
    )

    filtered = _drop_unchanged_beliefs_compared_to_db(candidate, bdf_db=bdf_db)
    assert len(filtered) == 0, (
        "Unchanged candidate (value=42.0 for event_start_1) should be dropped: "
        "the latest prior belief for event_start_1 already has the same value. "
        "Without the event_start filter the code wrongly picks T2's newer belief_time "
        "as most_recent_bt and compares against T2's value instead of T1's."
    )


def test_drop_unchanged_beliefs_preserves_index_names_with_mixed_groups(
    setup_beliefs, db
):
    """drop_unchanged_beliefs must preserve all MultiIndex level names when some event_starts
    are already in the DB (those groups become empty after filtering) while others are new.

    Regression test for a pandas 2.x bug where groupby(...).apply() drops level names
    for non-grouped levels when mixed empty/non-empty groups are concatenated and the
    index level order of the applied function's output differs from the groupby input.

    Without the fix (reorder_levels to canonical order before groupby + restoring names
    after apply), the returned DataFrame has None for the 'source' and
    'cumulative_probability' level names, causing the subsequent reorder_levels() call
    in drop_unchanged_beliefs to raise KeyError: 'Level source not found'.
    """
    sensor = get_test_sensor(db)
    source = DataSource(name="Mixed groups repro source", type="demo script")
    db.session.add(source)
    db.session.commit()

    belief_time = pd.Timestamp("2021-03-27 08:00:00+00:00")
    # T1: already stored in DB with the same value → will become an empty group in apply()
    event_start_existing = pd.Timestamp("2021-03-28 16:00:00+00:00")
    # T2: not yet in DB → will become a non-empty group in apply()
    event_start_new = pd.Timestamp("2021-03-28 17:00:00+00:00")
    existing_value = 42.0
    new_value = 99.0

    # Pre-populate the DB with a belief for T1
    bdf_seed = BeliefsDataFrame(
        [
            TimedBelief(
                sensor=sensor,
                source=source,
                event_start=event_start_existing,
                belief_time=belief_time,
                event_value=existing_value,
            )
        ]
    )
    save_to_db(bdf_seed)

    # Candidate BDF spans both T1 (unchanged, same value) and T2 (new)
    bdf_candidate = BeliefsDataFrame(
        [
            TimedBelief(
                sensor=sensor,
                source=source,
                event_start=event_start_existing,
                belief_time=belief_time,
                event_value=existing_value,  # identical → should be dropped
            ),
            TimedBelief(
                sensor=sensor,
                source=source,
                event_start=event_start_new,
                belief_time=belief_time,
                event_value=new_value,  # new → should be kept
            ),
        ]
    )
    # Simulate the non-canonical index level order observed in production (e.g. after
    # passing through pandas reset_index/set_index round-trips in reporters).  The bug
    # only manifests when cumulative_probability appears before source in the index.
    bdf_candidate = bdf_candidate.reorder_levels(
        ["event_start", "belief_time", "cumulative_probability", "source"]
    )

    # This call must not raise KeyError: 'Level source not found'
    result = drop_unchanged_beliefs(bdf_candidate)

    # The result must have all four named index levels, in the order given
    assert result.index.names == [
        "event_start",
        "belief_time",
        "cumulative_probability",
        "source",
    ], f"Index level names were corrupted: {result.index.names}"

    # The unchanged belief for T1 must have been dropped; the new T2 belief must remain
    assert (
        len(result) == 1
    ), f"Expected only the new belief to survive, got {len(result)} rows"
    assert result.event_starts[0] == event_start_new


CANONICAL_ORDER = ["event_start", "belief_time", "source", "cumulative_probability"]


class _FakeSource(tb.BeliefSource):
    """A belief source with an ID, which needs no database."""

    def __init__(self, name: str, id: int | None):
        super().__init__(name)
        self.id = id


_SENSOR = tb.Sensor("fake", event_resolution=timedelta(hours=1))
_T0 = pd.Timestamp("2021-03-28 00:00", tz="UTC")
A = _FakeSource("A", 1)
B = _FakeSource("B", 2)


def _beliefs(rows: list[tuple]) -> BeliefsDataFrame:
    """Build beliefs from (event_start hour, belief_time hour, source, cumulative_probability, event_value) rows."""
    return BeliefsDataFrame(
        pd.DataFrame(
            {
                "event_start": [_T0 + pd.Timedelta(hours=r[0]) for r in rows],
                "belief_time": [_T0 + pd.Timedelta(hours=r[1]) for r in rows],
                "source": [r[2] for r in rows],
                "cumulative_probability": [r[3] for r in rows],
                "event_value": [r[4] for r in rows],
            }
        ),
        sensor=_SENSOR,
    )


def _drop_unchanged_beliefs_compared_to_db_reference(
    bdf: BeliefsDataFrame, bdf_db: BeliefsDataFrame
) -> BeliefsDataFrame:
    """Straightforward (slow) reference: keep a new belief unless it equals the last belief on record before it.

    "On record" means stored, or new and kept, so a new belief is compared with the beliefs saved together with it as well (#2686).
    Beliefs are compared whole, as their sorted (cumulative probability, value) pairs, with NaN equal to NaN.
    A stored belief comes before a new one at the same belief time.
    A source without ID matches nothing stored, and two such sources are not taken for the same one.
    """

    def source_key(source) -> object:
        return source.id if source.id is not None else ("unsaved", id(source))

    def beliefs(frame: BeliefsDataFrame, is_new: bool) -> dict[tuple, tuple]:
        pairs: dict[tuple, list] = {}
        for (event_start, belief_time, source, cp), value in zip(
            frame.index, frame["event_value"]
        ):
            key = (event_start, source_key(source), belief_time, is_new)
            pairs.setdefault(key, []).append((cp, None if pd.isna(value) else value))
        return {
            key: tuple(sorted(p, key=lambda pair: pair[0])) for key, p in pairs.items()
        }

    def by_belief_time(frame: BeliefsDataFrame) -> BeliefsDataFrame:
        return frame.convert_index_from_belief_horizon_to_time().reorder_levels(
            CANONICAL_ORDER
        )

    bdf = by_belief_time(bdf)
    series: dict[tuple, list] = {}
    for stored_or_new in (
        beliefs(by_belief_time(bdf_db), is_new=False) if not bdf_db.empty else {},
        beliefs(bdf, is_new=True),
    ):
        for (
            event_start,
            source,
            belief_time,
            is_new,
        ), distribution in stored_or_new.items():
            series.setdefault((event_start, source), []).append(
                (belief_time, is_new, distribution)
            )
    kept = set()
    for (event_start, source), items in series.items():
        on_record = None
        for belief_time, is_new, distribution in sorted(
            items, key=lambda item: item[:2]
        ):
            if is_new and distribution == on_record:
                continue  # unchanged, so what is on record stays as it was
            if is_new:
                kept.add((event_start, source, belief_time))
            on_record = distribution
    mask = [
        (event_start, source_key(source), belief_time) in kept
        for event_start, belief_time, source, _ in bdf.index
    ]
    return bdf[mask].sort_index()


def _rows(bdf: BeliefsDataFrame) -> list[tuple]:
    """(event_start, belief_time, source, cumulative_probability, event_value) per belief, sorted."""
    bdf = bdf.sort_index()
    return [(*index, value) for index, value in zip(bdf.index, bdf["event_value"])]


def test_drop_unchanged_compared_to_db_per_source_and_probabilistic():
    """Unchanged beliefs are dropped per source; a changed probabilistic belief is kept whole; NaN equals NaN; a source without ID matches nothing."""
    stored = _beliefs(
        [
            (0, 0, A, 0.5, 1.0),
            (0, 0, B, 0.5, 7.0),
            (1, 0, A, 0.2, 1.0),
            (1, 0, A, 0.8, 3.0),
            (2, 0, A, 0.5, np.nan),
            (3, 0, A, 0.5, 5.0),
        ]
    )
    candidates = _beliefs(
        [
            (0, 1, A, 0.5, 1.0),  # unchanged for A: dropped
            (0, 1, B, 0.5, 8.0),  # changed for B: kept
            (0, 1, _FakeSource("new", None), 0.5, 1.0),  # not stored yet: kept
            (1, 1, A, 0.2, 1.0),  # probabilistic, only 0.8 changed: kept whole
            (1, 1, A, 0.8, 4.0),
            (2, 1, A, 0.5, np.nan),  # NaN unchanged: dropped
            (3, 1, A, 0.5, 6.0),  # changed: kept
            (4, 1, A, 0.5, 9.0),  # nothing stored for this event: kept
        ]
    )
    result = _drop_unchanged_beliefs_compared_to_db(candidates, bdf_db=stored)
    assert result.index.names == CANONICAL_ORDER
    assert [(r[0] - _T0, r[2].name, r[3]) for r in _rows(result)] == [
        (pd.Timedelta(hours=0), "B", 0.5),
        (pd.Timedelta(hours=0), "new", 0.5),
        (pd.Timedelta(hours=1), "A", 0.2),
        (pd.Timedelta(hours=1), "A", 0.8),
        (pd.Timedelta(hours=3), "A", 0.5),
        (pd.Timedelta(hours=4), "A", 0.5),
    ]


def test_drop_unchanged_compared_to_db_compares_with_the_latest_prior_belief_only():
    """A candidate is compared with the latest stored belief up to and including its belief time; older and later stored beliefs are ignored."""
    stored = _beliefs(
        [
            (0, 0, A, 0.5, 2.0),
            (0, 1, A, 0.5, 1.0),
            (1, 1, A, 0.5, 4.0),
            (2, 5, A, 0.5, 3.0),
        ]
    )
    candidates = _beliefs(
        [
            (0, 2, A, 0.5, 2.0),  # equals an older belief, not the latest prior: kept
            (1, 1, A, 0.5, 4.0),  # exact duplicate (same belief time): dropped
            (2, 1, A, 0.5, 3.0),  # older than every stored belief: kept
        ]
    )
    result = _drop_unchanged_beliefs_compared_to_db(candidates, bdf_db=stored)
    assert [(r[0] - _T0, r[4]) for r in _rows(result)] == [
        (pd.Timedelta(hours=0), 2.0),
        (pd.Timedelta(hours=2), 3.0),
    ]


def test_drop_unchanged_compared_to_db_mixed_timezone_and_resolution():
    """Candidates and stored beliefs may use other time zones and datetime resolutions."""
    stored = _beliefs([(0, 0, A, 0.5, 1.0), (1, 0, A, 0.5, 2.0)])
    candidates = _beliefs([(0, 1, A, 0.5, 1.0), (1, 1, A, 0.5, 3.0)])
    stored = tb_utils.replace_multi_index_level(
        stored,
        "event_start",
        stored.event_starts.tz_convert("Europe/Amsterdam").as_unit("us"),
    )
    stored = tb_utils.replace_multi_index_level(
        stored, "belief_time", stored.belief_times.as_unit("us")
    )
    result = _drop_unchanged_beliefs_compared_to_db(candidates, bdf_db=stored)
    assert [r[4] for r in _rows(result)] == [3.0]


@pytest.mark.parametrize(
    "stored_belief_time, candidate_belief_time",
    [
        # Events in the repeated hour, believed days before.
        ("2025-10-24 08:00", "2025-10-24 10:00"),
        # Belief times in it too: each event believed one hour ahead, by both frames.
        (timedelta(hours=1), timedelta(hours=1)),
    ],
    ids=["event-starts", "event-starts-and-belief-times"],
)
def test_drop_unchanged_compared_to_db_over_the_repeated_hour_of_a_clock_change(
    stored_belief_time: str | timedelta, candidate_belief_time: str | timedelta
):
    """Stored beliefs in UTC and candidates in local time can meet in the hour that a clock change repeats.

    On 26 October 2025, Amsterdam passes 02:00-03:00 twice.
    A time in the second pass equals its UTC instant but hashes like the first pass's (PEP 495 leaves fold out of the hash),
    so a column mixing both time zones could hold the same instant twice as far as hashing goes,
    which made the comparison's sort fail with "Categorical categories must be unique".
    Whether the hash table trips on it depends on its size, so the frames are two days of quarter-hours, as in the save that failed.
    Event starts and belief times are both keys, so the second case also puts belief times in the repeated hour, one per event, as a forecast at a fixed horizon does.
    """
    sensor = tb.Sensor("quarter-hourly", event_resolution=timedelta(minutes=15))
    starts = pd.date_range(
        "2025-10-25 00:00", "2025-10-27 00:00", freq="15min", tz="UTC", inclusive="left"
    )
    changed = pd.Timestamp("2025-10-26 01:15", tz="UTC")  # 02:15 local, second pass

    def beliefs(belief_time: str | timedelta, tz: str, bump: bool) -> BeliefsDataFrame:
        belief_times = (
            starts - belief_time
            if isinstance(belief_time, timedelta)
            else pd.Timestamp(belief_time, tz="UTC")
        )
        return BeliefsDataFrame(
            pd.DataFrame(
                {
                    "event_start": starts.tz_convert(tz),
                    "belief_time": belief_times.tz_convert(tz),
                    "source": A,
                    "cumulative_probability": 0.5,
                    "event_value": [
                        2.0 if bump and start == changed else 1.0 for start in starts
                    ],
                }
            ),
            sensor=sensor,
        )

    stored = beliefs(stored_belief_time, "UTC", bump=False)
    candidates = beliefs(candidate_belief_time, "Europe/Amsterdam", bump=True)

    result = _drop_unchanged_beliefs_compared_to_db(candidates, bdf_db=stored)

    assert [(r[0], r[4]) for r in _rows(result)] == [(changed, 2.0)]


def test_drop_unchanged_compared_to_db_matches_reference():
    """The vectorised comparison agrees with the straightforward reference on random cases."""
    rng = np.random.default_rng(0)

    def random_beliefs(sources: list, cps: list) -> BeliefsDataFrame:
        rows = []
        for event in range(rng.integers(1, 6)):
            for source in sources:
                for bt in rng.choice(8, size=rng.integers(1, 4), replace=False):
                    for cp in cps:
                        value = (
                            float(rng.integers(0, 3)) if rng.random() > 0.1 else np.nan
                        )
                        rows.append((event, int(bt), source, cp, value))
        return _beliefs(rows)

    for _ in range(8):
        sources = [A, B, _FakeSource("C", 3)][: rng.integers(1, 4)]
        cps = [[0.5], [0.2, 0.5, 0.8]][rng.integers(0, 2)]
        stored = random_beliefs(sources, cps)
        candidates = random_beliefs(sources, cps)
        expected = _drop_unchanged_beliefs_compared_to_db_reference(candidates, stored)
        # The kept rows come back in the candidates' row order, the reference's sorted
        result = _drop_unchanged_beliefs_compared_to_db(
            candidates, bdf_db=stored
        ).sort_index()
        assert result.index.names == expected.index.names
        assert list(result.index) == list(expected.index)
        np.testing.assert_array_equal(
            result["event_value"].to_numpy(), expected["event_value"].to_numpy()
        )


@pytest.mark.parametrize("seed", range(20))
def test_drop_unchanged_compared_to_db_matches_reference_with_mixed_beliefs(seed):
    """The vectorised comparison agrees with the reference also when beliefs vary in shape and sources are not saved yet.

    Each belief draws its own set of cumulative probabilities, so deterministic and probabilistic beliefs follow one another,
    and two different sources without ID join the new beliefs.
    """
    rng = np.random.default_rng(seed)
    unsaved = [_FakeSource("unsaved 1", None), _FakeSource("unsaved 2", None)]

    def random_beliefs(sources: list, cps_options: list) -> BeliefsDataFrame:
        rows = []
        for event in range(rng.integers(1, 6)):
            for source in sources:
                for bt in rng.choice(8, size=rng.integers(1, 5), replace=False):
                    for cp in cps_options[rng.integers(0, len(cps_options))]:
                        value = (
                            float(rng.integers(0, 3)) if rng.random() > 0.1 else np.nan
                        )
                        rows.append((event, int(bt), source, cp, value))
        return _beliefs(rows)

    def comparable(bdf: BeliefsDataFrame) -> list[tuple]:
        return sorted(
            (str(es), str(bt), source.name, cp, None if pd.isna(value) else value)
            for es, bt, source, cp, value in _rows(bdf)
        )

    for _ in range(10):
        sources = [A, B, _FakeSource("C", 3)][: rng.integers(1, 4)]
        cps_options = [[0.5], [0.2, 0.5, 0.8]]
        stored = random_beliefs(sources, cps_options)
        candidates = random_beliefs(sources + unsaved, cps_options)
        expected = _drop_unchanged_beliefs_compared_to_db_reference(candidates, stored)
        result = _drop_unchanged_beliefs_compared_to_db(candidates, bdf_db=stored)
        assert comparable(result) == comparable(expected)


def test_save_exact_duplicate_deterministic_belief(setup_beliefs, db):
    """Saving an exact duplicate deterministic belief should succeed without errors."""

    # Get beliefs from the database
    sensor = get_test_sensor(db)
    bdf = sensor.search_beliefs(
        source="ENTSO-E",
        most_recent_beliefs_only=False,
    )
    assert not bdf.empty

    # Get the first belief to test with (it should be deterministic)
    test_bdf = bdf.iloc[:1].copy()

    num_beliefs_before = len(sensor.search_beliefs(most_recent_beliefs_only=False))

    # Try to save the exact same belief again (with save_changed_beliefs_only=True, duplicates are dropped)
    save_to_db(test_bdf, save_changed_beliefs_only=True)

    # Verify that the save succeeded and the belief count remained the same
    num_beliefs_after = len(sensor.search_beliefs(most_recent_beliefs_only=False))
    # The count should remain the same (unchanged beliefs are dropped by save_to_db)
    assert num_beliefs_after == num_beliefs_before


def test_save_duplicate_probabilistic_belief_with_different_cp(
    db, setup_probabilistic_beliefs
):
    """Saving a duplicate probabilistic belief (same event_start/source/belief_time but different cp) should succeed.

    This tests that multiple cumulative probabilities for the same event can coexist.
    """

    sensor = setup_probabilistic_beliefs["epex_da"]["sensor"]
    bdf = sensor.search_beliefs(source="ENTSO-E", most_recent_beliefs_only=False)
    assert not bdf.empty
    assert (
        bdf.lineage.probabilistic_depth > 1
    ), "Expected probabilistic data for this test"

    # Create a new belief with different cp values but same event_start/source/belief_time
    # Get the first probabilistic belief and add a new cp value
    first_belief = bdf.iloc[:1].copy()

    # Create a new row with a different cp value (e.g., 0.7) by resetting and recreating the index
    new_cp_belief = first_belief.reset_index()
    new_cp_belief["cumulative_probability"] = 0.7
    new_cp_belief = new_cp_belief.set_index(
        ["event_start", "belief_time", "source", "cumulative_probability"]
    )

    # Try to save this new probabilistic belief variant
    save_to_db(new_cp_belief, save_changed_beliefs_only=False)

    # Verify that the save succeeded
    bdf_after = sensor.search_beliefs(source="ENTSO-E", most_recent_beliefs_only=False)
    # The belief should have been added
    assert len(bdf_after) >= len(bdf)


def test_save_deterministic_belief_with_different_event_value_raises_error(
    setup_beliefs, db
):
    """Saving a deterministic belief with same event_start/source/belief_time but different event_value should raise an error.

    This tests that replacing beliefs (changing the history) is not allowed.
    """

    # Get a deterministic belief from the database
    sensor = get_test_sensor(db)
    bdf = sensor.search_beliefs(
        source="ENTSO-E",
        most_recent_beliefs_only=False,
    )
    # Filter to only deterministic beliefs
    deterministic_bdf = bdf[
        ~bdf.index.get_level_values("cumulative_probability").isin([0.2, 0.5])
    ]
    assert not deterministic_bdf.empty

    # Modify the event value of the first belief
    modified_bdf = deterministic_bdf.iloc[:1].copy()
    modified_bdf.iloc[0, 0] = (
        modified_bdf.iloc[0, 0] + 999
    )  # Change the value significantly

    # Try to save this modified belief - it should raise an IntegrityError, because we're trying to replace an existing belief
    with pytest.raises(IntegrityError):
        save_to_db(modified_bdf, save_changed_beliefs_only=False)
        db.session.flush()  # Force the error to be raised

    # Rollback the session to clean up after the failed transaction
    db.session.rollback()


def test_save_probabilistic_belief_with_different_event_value_raises_error(
    db, setup_probabilistic_beliefs
):
    """Saving a probabilistic belief with same event_start/source/belief_time/cp but different event_value should raise an error.

    This tests that replacing beliefs (changing the history) is not allowed, even for probabilistic beliefs.
    """

    sensor = setup_probabilistic_beliefs["epex_da"]["sensor"]
    bdf = sensor.search_beliefs(most_recent_beliefs_only=False)
    assert not bdf.empty
    assert (
        bdf.lineage.probabilistic_depth > 1
    ), "Expected probabilistic data for this test"

    # Modify the event value of the first belief
    modified_bdf = bdf.iloc[:1].copy()
    modified_bdf.iloc[0, 0] = (
        modified_bdf.iloc[0, 0] + 999
    )  # Change the value significantly

    # Try to save this modified belief - it should raise an IntegrityError
    with pytest.raises(IntegrityError):
        save_to_db(modified_bdf, save_changed_beliefs_only=False)
        db.session.flush()  # Force the error to be raised

    # Rollback the session to clean up after the failed transaction
    db.session.rollback()


"""
The last tests intentionally trigger database errors and call db.session.rollback() to recover.
These rollbacks here corrupt the sensor / belief state that subsequent tests in this module may rely on.
The tests themselves seem to rely on earlier tests in this module.
Add new tests in this module above the tests that roll back the session.
If added below, they may pass in isolation, but fail if the whole module is ran.
"""


def _beliefs_from_two_sources(
    measured: bool,
    belief_times_per_event: int = 1,
    probabilities: tuple[float, ...] = (0.5,),
) -> tb.BeliefsDataFrame:
    """Two hours of quarter-hourly values from two sources, with one event missing for one of them.

    :param measured: whether each event has a belief time of its own, rather than one shared by all events
    """
    sources = [DataSource(id=i, name=f"source {i}", type="demo script") for i in (2, 1)]
    event_starts = pd.date_range("2026-03-28 23:15", periods=8, freq="15min", tz="UTC")
    records = [
        dict(
            event_start=event_start.tz_convert("Europe/Amsterdam"),
            belief_time=(event_start if measured else event_starts[0])
            + pd.Timedelta(minutes=15 + s + 60 * b),
            source=source,
            cumulative_probability=probability,
            event_value=float(e**2 + 100 * s + 1000 * b) + probability,
        )
        for e, event_start in enumerate(event_starts)
        for s, source in enumerate(sources)
        for b in range(belief_times_per_event)
        for probability in probabilities
        if (e, s) != (2, 1)
    ]
    sensor = tb.Sensor("power", event_resolution=timedelta(minutes=15))
    return tb.BeliefsDataFrame(pd.DataFrame(records), sensor=sensor)


def _forbid_resampling_by_timely_beliefs(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("This should not need the slow track of timely-beliefs.")

    monkeypatch.setattr(tb.BeliefsDataFrame, "resample_events", fail)


@pytest.mark.parametrize("measured", [False, True])
@pytest.mark.parametrize(
    "resolution, keep_only_most_recent_belief, belief_times_per_event",
    [
        (timedelta(hours=1), True, 1),
        (timedelta(hours=1), False, 1),
        (timedelta(hours=1), False, 2),
        (timedelta(minutes=5), True, 1),
    ],
)
def test_resampling_beliefs_from_several_sources_agrees_with_timely_beliefs(
    monkeypatch,
    measured,
    resolution,
    keep_only_most_recent_belief,
    belief_times_per_event,
):
    """We skip the slow track of timely-beliefs for deterministic beliefs, but get the same result."""
    bdf = _beliefs_from_two_sources(measured, belief_times_per_event)
    expected = bdf.resample_events(
        resolution, keep_only_most_recent_belief=keep_only_most_recent_belief
    )
    _forbid_resampling_by_timely_beliefs(monkeypatch)
    resampled = resample_events(
        bdf, resolution, keep_only_most_recent_belief=keep_only_most_recent_belief
    )
    pd.testing.assert_frame_equal(
        resampled.reset_index(), expected.reset_index(), check_dtype=False
    )
    assert resampled.event_resolution == resolution
    assert resampled.sensor == bdf.sensor


def test_upsampling_measurements_from_several_sources_does_not_repeat_beliefs(
    monkeypatch,
):
    """Each belief is split over the new events once, keeping its own belief time.

    Repeating beliefs at each later belief time made the number of rows grow with the square of the number of events.
    """
    bdf = _beliefs_from_two_sources(measured=True)
    _forbid_resampling_by_timely_beliefs(monkeypatch)
    resampled = resample_events(bdf, timedelta(minutes=5))
    assert len(resampled) == 3 * len(bdf)
    first_of_each_belief = resampled[
        resampled.index.get_level_values("event_start").isin(
            bdf.index.get_level_values("event_start")
        )
    ]
    pd.testing.assert_frame_equal(
        first_of_each_belief.reset_index(),
        bdf.sort_index().reset_index(),
        check_dtype=False,
    )


@pytest.mark.parametrize("keep_only_most_recent_belief", [False, True])
def test_downsampling_does_not_depend_on_the_order_of_the_beliefs(
    keep_only_most_recent_belief,
):
    """A new event starts with the earliest event we know of, also if that is not the first row."""
    bdf = _beliefs_from_two_sources(measured=True)
    in_order, reversed_order = (
        resample_events(
            beliefs,
            timedelta(hours=1),
            keep_only_most_recent_belief=keep_only_most_recent_belief,
        )
        for beliefs in (bdf.sort_index(), bdf.sort_index(ascending=False))
    )
    pd.testing.assert_frame_equal(reversed_order, in_order)


@pytest.mark.parametrize("keep_only_most_recent_belief", [False, True])
def test_resampling_probabilistic_beliefs_is_left_to_timely_beliefs(
    monkeypatch, keep_only_most_recent_belief
):
    """Averaging the values of each probability is not the distribution of the average."""
    bdf = _beliefs_from_two_sources(measured=False, probabilities=(0.2, 0.8))
    _forbid_resampling_by_timely_beliefs(monkeypatch)
    with pytest.raises(AssertionError, match="slow track"):
        resample_events(
            bdf,
            timedelta(hours=1),
            keep_only_most_recent_belief=keep_only_most_recent_belief,
        )


def test_each_forecast_gets_the_value_of_its_horizon(app):
    """A row holds the forecasts made at one time, with a column for each horizon."""
    sensor = tb.Sensor("power", event_resolution=timedelta(hours=1))
    sensor.id = 1
    made_at = pd.date_range("2026-01-01", periods=2, freq="h")
    forecasts = pd.DataFrame(
        [[0.0, 11.0, 12.0, 13.0], [0.0, 21.0, 22.0, 23.0]],
        columns=["power (ID: 1)", "1h", "2h", "3h"],
        index=pd.MultiIndex.from_arrays(
            [made_at, made_at], names=["event_start", "belief_time"]
        ),
    )
    bdf = data_to_bdf(
        data=forecasts,
        horizon=3,
        probabilistic=False,
        target_sensor=sensor,
        sensor_to_save=sensor,
        data_source=DataSource(id=1, name="forecaster", type="forecaster"),
        refresh_source=False,
    )
    values = {
        (belief_time.hour, event_start.hour): value
        for (event_start, belief_time, *_), value in bdf["event_value"].items()
    }
    assert values == {
        (0, 1): 11,
        (0, 2): 12,
        (0, 3): 13,
        (1, 2): 21,
        (1, 3): 22,
        (1, 4): 23,
    }
