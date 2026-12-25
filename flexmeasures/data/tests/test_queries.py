from __future__ import annotations
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import pytest
import pytz
import timely_beliefs as tb
from sqlalchemy import select, text
from timely_beliefs.beliefs.materialized_views import (
    MVIEW_NAME,
    create_mview_ddl,
    drop_mview_ddl,
)

from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.models.planning.utils import initialize_index
from flexmeasures.data.models.time_series import Sensor, TimedBelief
from flexmeasures.data.queries.utils import (
    multiply_dataframe_with_deterministic_beliefs,
    simplify_index,
)
from flexmeasures.tests.utils import QueryCounter, get_power_sensor, get_test_sensor


@pytest.mark.parametrize(
    "query_start, query_end, num_values",
    [
        (
            datetime(2015, 1, 1, tzinfo=pytz.utc),
            datetime(2015, 1, 2, tzinfo=pytz.utc),
            96,
        ),
        (datetime(2015, 1, 1, tzinfo=pytz.utc), None, 96),
        (None, datetime(2015, 1, 2, tzinfo=pytz.utc), 96),
        (None, None, 96),
        (
            datetime(2015, 1, 1, tzinfo=pytz.utc),
            datetime(2015, 1, 1, 12, tzinfo=pytz.utc),
            48,
        ),
        (None, datetime(2015, 1, 1, 12, tzinfo=pytz.utc), 48),
        # (
        #     datetime(1957, 1, 1, tzinfo=pytz.utc),
        #     datetime(1957, 1, 2, tzinfo=pytz.utc),
        #     0,
        # ),  # test empty BeliefsDataFrame  # todo: uncomment when this if fixed: https://github.com/pandas-dev/pandas/issues/30517
    ],
)
def test_collect_power(db, app, query_start, query_end, num_values, setup_test_data):
    # asset has only 1 power sensor
    wind_device_1: Sensor = get_power_sensor(setup_test_data["wind-asset-1"])
    data = db.session.scalars(
        select(TimedBelief).filter(TimedBelief.sensor_id == wind_device_1.id)
    ).all()
    print(data)
    bdf: tb.BeliefsDataFrame = TimedBelief.search(
        wind_device_1,
        event_starts_after=query_start,
        event_ends_before=query_end,
    )
    print(bdf)
    assert (
        bdf.index.names[0] == "event_start"
    )  # first index level of collect function should be event_start, so that df.loc[] refers to event_start
    assert pd.api.types.is_timedelta64_dtype(
        bdf.convert_index_from_belief_time_to_horizon().index.get_level_values(
            "belief_horizon"
        )
    )  # dtype of belief_horizon is timedelta64[ns], so the minimum horizon on an empty BeliefsDataFrame is NaT instead of NaN
    assert len(bdf) == num_values
    for v1, v2 in zip(bdf["event_value"].tolist(), data):
        assert abs(v1 - v2.event_value) < 10**-6


@pytest.mark.parametrize(
    "query_start, query_end, resolution, num_values",
    [
        (
            datetime(2015, 1, 1, tzinfo=pytz.utc),
            datetime(2015, 1, 2, tzinfo=pytz.utc),
            timedelta(minutes=15),
            96,
        ),
        (
            datetime(2015, 1, 1, tzinfo=pytz.utc),
            datetime(2015, 1, 2, tzinfo=pytz.utc),
            timedelta(minutes=30),
            48,
        ),
        (
            datetime(2015, 1, 1, tzinfo=pytz.utc),
            datetime(2015, 1, 2, tzinfo=pytz.utc),
            "30min",
            48,
        ),
        (
            datetime(2015, 1, 1, tzinfo=pytz.utc),
            datetime(2015, 1, 2, tzinfo=pytz.utc),
            "PT45M",
            32,
        ),
    ],
)
def test_collect_power_resampled(
    db, app, query_start, query_end, resolution, num_values, setup_test_data
):
    # asset has only 1 power sensor
    wind_device_1: Sensor = get_power_sensor(setup_test_data["wind-asset-1"])
    bdf: tb.BeliefsDataFrame = TimedBelief.search(
        wind_device_1.name,
        event_starts_after=query_start,
        event_ends_before=query_end,
        resolution=resolution,
        most_recent_beliefs_only=True,
    )
    print(bdf)
    assert len(bdf) == num_values


def test_multiplication():
    df1 = pd.DataFrame(
        [[30.0, timedelta(hours=3)]],
        index=initialize_index("2000-01-01 10:00", "2000-01-01 15:00", resolution="1h"),
        columns=["event_value", "belief_horizon"],
    )
    df2 = pd.DataFrame(
        [[10.0, timedelta(hours=1)]],
        index=initialize_index("2000-01-01 13:00", "2000-01-01 18:00", resolution="1h"),
        columns=["event_value", "belief_horizon"],
    )
    df = multiply_dataframe_with_deterministic_beliefs(df1, df2)
    df_compare = pd.concat(
        [
            pd.DataFrame(
                [[np.nan, timedelta(hours=3)]],
                index=initialize_index(
                    "2000-01-01 10:00", "2000-01-01 13:00", resolution="1h"
                ),
                columns=["event_value", "belief_horizon"],
            ),
            pd.DataFrame(
                [[300.0, timedelta(hours=1)]],
                index=initialize_index(
                    "2000-01-01 13:00", "2000-01-01 15:00", resolution="1h"
                ),
                columns=["event_value", "belief_horizon"],
            ),
            pd.DataFrame(
                [[np.nan, timedelta(hours=1)]],
                index=initialize_index(
                    "2000-01-01 15:00", "2000-01-01 18:00", resolution="1h"
                ),
                columns=["event_value", "belief_horizon"],
            ),
        ],
        axis=0,
    )
    pd.testing.assert_frame_equal(df, df_compare)


def test_multiplication_with_one_empty_dataframe():
    df1 = pd.DataFrame(
        [],
        columns=["event_value", "belief_horizon"],
    )
    # set correct types
    df1["event_value"] = pd.to_numeric(df1["event_value"])
    df1["belief_horizon"] = pd.to_timedelta(df1["belief_horizon"])

    df2 = pd.DataFrame(
        [[10.0, timedelta(hours=1)]],
        index=initialize_index("2000-01-01 13:00", "2000-01-01 18:00", resolution="1h"),
        columns=["event_value", "belief_horizon"],
    )

    df_compare = pd.DataFrame(
        [[np.nan, timedelta(hours=1)]],
        index=initialize_index("2000-01-01 13:00", "2000-01-01 18:00", resolution="1h"),
        columns=["event_value", "belief_horizon"],
    )
    # set correct types
    df_compare["event_value"] = pd.to_numeric(df_compare["event_value"])
    df_compare["belief_horizon"] = pd.to_timedelta(df_compare["belief_horizon"])

    df = multiply_dataframe_with_deterministic_beliefs(df1, df2)
    pd.testing.assert_frame_equal(df, df_compare)


def test_multiplication_with_both_empty_dataframe():
    df1 = pd.DataFrame(
        [],
        columns=["event_value", "belief_horizon"],
    )
    # set correct types
    df1["event_value"] = pd.to_numeric(df1["event_value"])
    df1["belief_horizon"] = pd.to_timedelta(df1["belief_horizon"])

    df2 = pd.DataFrame(
        [],
        columns=["event_value", "belief_horizon"],
    )
    # set correct types
    df2["event_value"] = pd.to_numeric(df2["event_value"])
    df2["belief_horizon"] = pd.to_timedelta(df2["belief_horizon"])

    df_compare = pd.DataFrame(
        [],
        columns=["event_value", "belief_horizon"],
    )
    # set correct types
    df_compare["event_value"] = pd.to_numeric(df_compare["event_value"])
    df_compare["belief_horizon"] = pd.to_timedelta(df_compare["belief_horizon"])

    df = multiply_dataframe_with_deterministic_beliefs(df1, df2)
    pd.testing.assert_frame_equal(df, df_compare)


@pytest.mark.parametrize("check_empty_frame", [True, False])
def test_simplify_index(setup_test_data, check_empty_frame):
    """Check whether simplify_index retains the event resolution."""
    # asset has only 1 power sensor
    wind_device_1: Sensor = get_power_sensor(setup_test_data["wind-asset-1"])
    bdf: tb.BeliefsDataFrame = TimedBelief.search(
        wind_device_1.name,
        event_starts_after=datetime(2015, 1, 1, tzinfo=pytz.utc),
        event_ends_before=datetime(2015, 1, 2, tzinfo=pytz.utc),
        resolution=timedelta(minutes=15),
    ).convert_index_from_belief_time_to_horizon()
    if check_empty_frame:
        # We empty the BeliefsDataFrame, which retains the metadata such as sensor and resolution
        bdf = bdf.iloc[0:0, :]
    df = simplify_index(bdf)
    assert df.event_resolution == timedelta(minutes=15)


def test_query_beliefs(setup_beliefs, db):
    """Check various ways of querying for beliefs."""
    sensor = get_test_sensor(db)
    source = db.session.execute(
        select(DataSource).filter_by(name="ENTSO-E")
    ).scalar_one_or_none()
    bdfs = [
        TimedBelief.search(sensor, source=source, most_recent_beliefs_only=False),
        TimedBelief.search(sensor.id, source=source, most_recent_beliefs_only=False),
        TimedBelief.search(sensor.name, source=source, most_recent_beliefs_only=False),
        sensor.search_beliefs(source=source, most_recent_beliefs_only=False),
        tb.BeliefsDataFrame(sensor.beliefs)[
            tb.BeliefsDataFrame(sensor.beliefs).index.get_level_values("source")
            == source
        ],
    ]
    for bdf in bdfs:
        assert sensor.event_resolution == timedelta(hours=1)
        assert bdf.event_resolution == timedelta(hours=1)
        assert len(bdf) == setup_beliefs


def test_persist_beliefs(setup_beliefs, setup_test_data, db):
    """Check whether persisting beliefs works.

    We load the already set up beliefs, and form new beliefs an hour later.
    """
    sensor = get_test_sensor(db)
    source = db.session.execute(
        select(DataSource).filter_by(name="ENTSO-E")
    ).scalar_one_or_none()
    bdf: tb.BeliefsDataFrame = TimedBelief.search(
        sensor, source=source, most_recent_beliefs_only=False
    )

    # Form new beliefs
    df = bdf.reset_index()
    df["belief_time"] = df["belief_time"] + timedelta(hours=1)
    df["event_value"] = df["event_value"] * 10
    bdf = df.set_index(
        ["event_start", "belief_time", "source", "cumulative_probability"]
    )

    TimedBelief.add(bdf)
    bdf: tb.BeliefsDataFrame = TimedBelief.search(
        sensor, source=source, most_recent_beliefs_only=False
    )
    assert len(bdf) == setup_beliefs * 2


def test_search_sources(db, setup_multiple_sources):
    test_sensor, s1, s2, s3 = setup_multiple_sources

    def get_sources_names(vec: list[DataSource]) -> list[str]:
        return [s.name for s in vec]

    # no filter
    assert get_sources_names(test_sensor.search_data_sources()) == ["S1", "S2", "S3"]

    # exclude results by type
    assert get_sources_names(
        test_sensor.search_data_sources(exclude_source_types=["type 1"])
    ) == ["S2", "S3"]

    # filter by type
    assert get_sources_names(
        test_sensor.search_data_sources(source_types=["type 2"])
    ) == ["S2"]

    # time window filter
    assert get_sources_names(
        test_sensor.search_data_sources(
            event_starts_after=pd.Timestamp("2024-01-01T00:00:00+01:00"),
            event_ends_before=pd.Timestamp("2024-01-02T00:00:00+01:00"),
        )
    ) == ["S1", "S2"]


def test_search_beliefs_account_id_filter(db, setup_sources_with_accounts):
    """Check that search_beliefs with account_id only returns beliefs from sources
    belonging to the specified account.

    We set up three sources:
    - source_account_a: belongs to the Prosumer account
    - source_account_b: belongs to the Supplier account
    - source_no_account: no account assigned

    Filtering by account_a should return only source_account_a's belief,
    filtering by account_b should return only source_account_b's belief,
    filtering by both accounts should return beliefs from both sources,
    and filtering with no account_id should return all three beliefs.
    """
    sensor, source_account_a, source_account_b, source_no_account = (
        setup_sources_with_accounts
    )

    # Filter by Prosumer account: should return only 1 belief
    bdf_a = sensor.search_beliefs(
        source_account_ids=source_account_a.account_id,
        most_recent_beliefs_only=False,
    )
    assert len(bdf_a) == 1
    assert bdf_a.index.get_level_values("source")[0] == source_account_a

    # Filter by Supplier account: should return only 1 belief
    bdf_b = sensor.search_beliefs(
        source_account_ids=source_account_b.account_id,
        most_recent_beliefs_only=False,
    )
    assert len(bdf_b) == 1
    assert bdf_b.index.get_level_values("source")[0] == source_account_b

    # Filter by both accounts: should return 2 beliefs
    bdf_ab = sensor.search_beliefs(
        source_account_ids=[source_account_a.account_id, source_account_b.account_id],
        most_recent_beliefs_only=False,
    )
    assert len(bdf_ab) == 2
    sources_ab = set(bdf_ab.index.get_level_values("source"))
    assert source_account_a in sources_ab
    assert source_account_b in sources_ab

    # No account_id filter: should return all 3 beliefs (from all 3 sources)
    bdf_all = sensor.search_beliefs(most_recent_beliefs_only=False)
    assert len(bdf_all) == 3

    # Empty list: matches nothing (consistent with SQL IN () semantics)
    bdf_empty_list = sensor.search_beliefs(
        source_account_ids=[],
        most_recent_beliefs_only=False,
    )
    assert len(bdf_empty_list) == 0


def test_timed_belief_search_account_id_filter(db, setup_sources_with_accounts):
    """Check that TimedBelief.search with account_id returns only beliefs from
    sources belonging to the specified account.
    """
    sensor, source_account_a, source_account_b, source_no_account = (
        setup_sources_with_accounts
    )

    # Filter by Prosumer account
    bdf = TimedBelief.search(
        sensor,
        source_account_ids=source_account_a.account_id,
        most_recent_beliefs_only=False,
    )
    assert len(bdf) == 1
    assert bdf.index.get_level_values("source")[0] == source_account_a

    # Filter by a non-existent account id: should return no beliefs
    bdf_empty = TimedBelief.search(
        sensor,
        source_account_ids=999999,
        most_recent_beliefs_only=False,
    )
    assert len(bdf_empty) == 0


def test_generic_asset_search_beliefs_account_id_filter(
    db, setup_sources_with_accounts
):
    """Check that GenericAsset.search_beliefs with account_id returns only beliefs
    from sources belonging to the specified account.
    """
    sensor, source_account_a, source_account_b, source_no_account = (
        setup_sources_with_accounts
    )
    asset = sensor.generic_asset

    # Filter by Prosumer account: should return only 1 belief
    bdf_dict_a = asset.search_beliefs(
        sensors=[sensor],
        source_account_ids=source_account_a.account_id,
        most_recent_beliefs_only=False,
    )
    bdf_a = bdf_dict_a[sensor]
    assert len(bdf_a) == 1
    assert bdf_a.index.get_level_values("source")[0] == source_account_a

    # No account_id filter: should return all 3 beliefs
    bdf_dict_all = asset.search_beliefs(
        sensors=[sensor],
        most_recent_beliefs_only=False,
    )
    bdf_all = bdf_dict_all[sensor]
    assert len(bdf_all) == 3


def test_user_source_ids_criterion(db, setup_markets, setup_roles_users):
    """Searching with user_source_ids should ignore other users' data,
    while leaving non-user sources unaffected."""
    from flexmeasures.data.models.user import User
    from flexmeasures.data.services.data_sources import get_or_create_source

    sensor = db.session.execute(
        select(Sensor).filter(Sensor.name == "epex_da")
    ).scalar_one_or_none()
    user_1 = get_or_create_source(
        db.session.get(User, setup_roles_users["Test Prosumer User"])
    )
    user_2 = get_or_create_source(
        db.session.get(User, setup_roles_users["Test Prosumer User 2"])
    )
    script = DataSource(name="test script", type="scheduling script")
    db.session.add(script)
    db.session.flush()
    db.session.add_all(
        TimedBelief(
            sensor=sensor,
            source=source,
            event_value=value,
            event_start="2021-04-01 00:00+02",
            belief_horizon=timedelta(0),
        )
        for value, source in [(1, user_1), (2, user_2), (3, script)]
    )

    bdf = TimedBelief.search(
        sensor,
        user_source_ids=[user_1.id],
        most_recent_beliefs_only=False,
    )
    returned_sources = set(bdf.index.get_level_values("source"))
    assert user_1 in returned_sources
    assert script in returned_sources, "non-user sources should be unaffected"
    assert user_2 not in returned_sources, "other users' data should be ignored"


class StatementRecorder(QueryCounter):
    """Count SQLAlchemy queries and keep their SQL text, so a test can say which queries ran."""

    def __init__(self, connection):
        super().__init__(connection)
        self.statements: list[str] = []

    def callback(self, conn, cursor, statement, *args, **kwargs):
        self.statements.append(statement)
        super().callback(conn, cursor, statement, *args, **kwargs)


@pytest.fixture
def most_recent_beliefs_mview(db):
    """Create the materialized view of most recent beliefs, as a host may have done, and drop it afterwards."""
    db.session.execute(text(create_mview_ddl(TimedBelief)))
    db.session.commit()
    yield
    db.session.rollback()
    db.session.execute(text(drop_mview_ddl()))
    db.session.commit()


def test_search_looks_up_the_materialized_view_once(setup_beliefs, db):
    """A search over several sensors should ask the database for the view of most recent beliefs once, not once per sensor."""
    sensors = db.session.scalars(select(Sensor).order_by(Sensor.id)).all()
    assert len(sensors) > 1
    with StatementRecorder(db.engine) as recorder:
        TimedBelief.search(sensors, most_recent_beliefs_only=True, sum_multiple=False)
    assert len([s for s in recorder.statements if "pg_matviews" in s]) == 1
    assert not [s for s in recorder.statements if MVIEW_NAME in s]


def test_search_reads_beliefs_once_per_group_of_sensors(setup_beliefs, db):
    """Without event or belief time filters, the sensors' resolutions and knowledge horizons do not matter, so they form one group:
    a search over several sensors should then read the beliefs table once, not once per sensor,
    and find the same beliefs for each sensor as a search for that sensor alone."""
    sensors = db.session.scalars(select(Sensor).order_by(Sensor.id)).all()
    assert len(sensors) > 1
    with StatementRecorder(db.engine) as recorder:
        bdfs = TimedBelief.search(sensors, sum_multiple=False)
    assert len([s for s in recorder.statements if "FROM timed_belief" in s]) == 1
    assert sum(len(bdf) for bdf in bdfs.values()) > 0
    for sensor in sensors:
        pd.testing.assert_frame_equal(
            bdfs[sensor].sort_index(),
            TimedBelief.search([sensor], sum_multiple=False)[sensor].sort_index(),
        )


def test_search_uses_the_materialized_view_where_it_exists(
    setup_beliefs, db, most_recent_beliefs_mview
):
    """Where a host created the view of most recent beliefs, a search should use it, and find the same beliefs as without it."""
    sensors = db.session.scalars(select(Sensor).order_by(Sensor.id)).all()
    with StatementRecorder(db.engine) as recorder:
        bdfs = TimedBelief.search(
            sensors, most_recent_beliefs_only=True, sum_multiple=False
        )
    assert len([s for s in recorder.statements if "pg_matviews" in s]) == 1
    # The sensors share their timing properties, so their beliefs are read from the view in one query.
    assert len([s for s in recorder.statements if MVIEW_NAME in s]) == 1

    db.session.execute(text(drop_mview_ddl()))
    bdfs_without_mview = TimedBelief.search(
        sensors, most_recent_beliefs_only=True, sum_multiple=False
    )
    assert sum(len(bdf) for bdf in bdfs.values()) > 0
    for sensor in sensors:
        pd.testing.assert_frame_equal(
            bdfs[sensor].sort_index(), bdfs_without_mview[sensor].sort_index()
        )


def test_search_does_not_look_up_the_materialized_view_when_it_is_not_needed(
    setup_beliefs, db
):
    """Only a search for the most recent beliefs can use the view, so other searches should not ask the database for it."""
    sensors = db.session.scalars(select(Sensor).order_by(Sensor.id)).all()
    with StatementRecorder(db.engine) as recorder:
        TimedBelief.search(sensors, most_recent_beliefs_only=False, sum_multiple=False)
    assert recorder.count > 0, "the search should have queried the database"
    assert not [s for s in recorder.statements if "pg_matviews" in s]


def test_sensor_as_dict_does_not_query_the_parent_asset(setup_beliefs, db):
    """Once an asset and its parent are loaded, describing the other sensors of that asset needs no more queries."""
    # Build a fresh asset with a parent, rather than give a shared fixture asset a parent.
    asset_type = get_test_sensor(db).generic_asset.generic_asset_type
    parent = GenericAsset(name="parent", generic_asset_type=asset_type)
    asset = GenericAsset(
        name="child", generic_asset_type=asset_type, parent_asset=parent
    )
    for name in ("first", "second", "third"):
        db.session.add(
            Sensor(
                name=name,
                generic_asset=asset,
                event_resolution=timedelta(minutes=15),
                unit="MW",
            )
        )
    db.session.flush()
    sensors = db.session.scalars(
        select(Sensor).filter_by(generic_asset_id=asset.id).order_by(Sensor.id)
    ).all()
    assert len(sensors) > 1
    assert sensors[0].as_dict["asset_id"] == asset.id  # loads the asset and its parent
    with StatementRecorder(db.engine) as recorder:
        for sensor in sensors[1:]:
            assert sensor.as_dict["asset_id"] == asset.id
    assert recorder.statements == []


@pytest.mark.parametrize(
    "belief_timing_filter",
    [
        dict(beliefs_before=datetime(2021, 3, 28, 16, tzinfo=pytz.utc)),
        dict(horizons_at_least=timedelta(0)),
    ],
)
def test_search_with_belief_timing_filters_does_not_look_up_the_materialized_view(
    setup_beliefs, db, belief_timing_filter
):
    """timely-beliefs cannot use the view of most recent beliefs with belief timing filters, so such a search should not ask the database for it."""
    sensors = db.session.scalars(select(Sensor).order_by(Sensor.id)).all()
    with StatementRecorder(db.engine) as recorder:
        TimedBelief.search(
            sensors,
            most_recent_beliefs_only=True,
            sum_multiple=False,
            **belief_timing_filter,
        )
    assert recorder.count > 0, "the search should have queried the database"
    assert not [s for s in recorder.statements if "pg_matviews" in s]


def test_events_occurring_after_and_before_mean_what_the_old_names_do(
    setup_beliefs, db
):
    """``events_occurring_after`` and ``events_occurring_before`` select the same events as ``event_starts_after`` and ``event_ends_before``.

    That is, the events that occur, at least in part, after or before the given time
    (see https://github.com/FlexMeasures/flexmeasures/issues/484):
    at 17:10, the hourly event that started at 17:00 is still going on, so it occurs after 17:10.
    """
    sensor = db.session.execute(
        select(Sensor).filter(Sensor.name == "epex_da")
    ).scalar_one()
    at = pd.Timestamp("2021-03-28 17:10+01")

    def event_starts(bdf):
        return sorted(set(bdf.event_starts))

    # Other tests in this module may add later beliefs to this sensor, so only these two events are checked.
    started_at_16, started_at_17 = pd.Timestamp("2021-03-28 16:00+01"), at.floor("h")
    after = sensor.search_beliefs(events_occurring_after=at)
    assert started_at_17 in event_starts(after)
    assert started_at_16 not in event_starts(after)
    assert event_starts(after) == event_starts(
        sensor.search_beliefs(event_starts_after=at)
    )

    before = sensor.search_beliefs(events_occurring_before=at)
    assert {started_at_16, started_at_17} <= set(event_starts(before))
    assert event_starts(before) == event_starts(
        sensor.search_beliefs(event_ends_before=at)
    )

    # TimedBelief.search and GenericAsset.search_beliefs take the new names too
    assert event_starts(
        TimedBelief.search(sensor, events_occurring_after=at)
    ) == event_starts(after)
    asset_bdfs = sensor.generic_asset.search_beliefs(
        sensors=[sensor], events_occurring_after=at
    )
    assert event_starts(asset_bdfs[sensor]) == event_starts(after)

    with pytest.raises(ValueError, match="not both"):
        sensor.search_beliefs(events_occurring_after=at, event_starts_after=at)


@pytest.mark.parametrize(
    "resolution, slot_start",
    [
        # At 17:10, the half-hour from 17:00 is still going on: it overlaps the window, so it stays.
        (timedelta(minutes=30), "2021-03-28 17:00+01"),
        # Two-hour slots are aligned to UTC: the one from 16:00 UTC (17:00+01) overlaps the window too,
        # rather than leaving nothing.
        (timedelta(hours=2), "2021-03-28 16:00+00"),
    ],
)
def test_resampled_search_keeps_slots_that_overlap_the_window(
    setup_beliefs, db, resolution, slot_start
):
    """With ``resolution``, every resampled slot that occurs at least in part within the window is kept, as without it.

    Before, only the slots wholly within the window were kept, so a slot still going on at the start of the window was dropped.
    """
    sensor = db.session.execute(
        select(Sensor).filter(Sensor.name == "epex_da")
    ).scalar_one()
    after, before = pd.Timestamp("2021-03-28 17:10+01"), pd.Timestamp(
        "2021-03-28 18:00+01"
    )

    for names in (
        dict(events_occurring_after=after, events_occurring_before=before),
        dict(event_starts_after=after, event_ends_before=before),
    ):
        bdf = sensor.search_beliefs(**names, resolution=resolution)
        starts = set(bdf.event_starts)
        assert pd.Timestamp(slot_start) in starts
        # each slot kept overlaps the window
        assert all(bdf.event_ends > after) and all(bdf.event_starts < before)


def test_resampled_search_with_one_bound(setup_beliefs, db):
    """With ``resolution`` and only one bound given, the other side is simply left open (before, this raised a TypeError)."""
    sensor = db.session.execute(
        select(Sensor).filter(Sensor.name == "epex_da")
    ).scalar_one()
    after = pd.Timestamp("2021-03-28 17:10+01")

    bdf = sensor.search_beliefs(
        events_occurring_after=after, resolution=timedelta(minutes=30)
    )
    assert pd.Timestamp("2021-03-28 17:00+01") in set(bdf.event_starts)
    assert all(bdf.event_ends > after)

    bdf = sensor.search_beliefs(
        events_occurring_before=after, resolution=timedelta(minutes=30)
    )
    assert pd.Timestamp("2021-03-28 16:00+01") in set(bdf.event_starts)
    assert all(bdf.event_starts < after)
