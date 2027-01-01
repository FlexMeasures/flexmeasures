from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from flexmeasures.cli.tests.utils import check_command_ran_without_error
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.models.time_series import Sensor, TimedBelief


def test_delete_beliefs_for_sensor(app, fresh_db, setup_dummy_data_fresh_db):
    """Delete the selected sensor's beliefs while leaving other sensors' data intact."""
    from flexmeasures.cli.data_delete import delete_beliefs

    sensor_id, other_sensor_id, _, _ = setup_dummy_data_fresh_db
    runner = app.test_cli_runner()

    result = runner.invoke(delete_beliefs, ["--sensor", str(sensor_id), "--force"])

    check_command_ran_without_error(result)
    assert "Removing 200 beliefs" in result.output
    assert "0 beliefs left" in result.output
    for current_id, expected_count in [(sensor_id, 0), (other_sensor_id, 200)]:
        count = fresh_db.session.scalar(
            select(func.count())
            .select_from(TimedBelief)
            .where(TimedBelief.sensor_id == current_id)
        )
        assert count == expected_count


@pytest.mark.parametrize(
    "with_source, start, end, quantifier, period, num_deleted, num_kept",
    [
        (False, None, None, "all ", "", 210, 0),
        (True, None, None, "", "", 200, 10),
        (
            True,
            "2023-04-11T00:00:00+00:00",
            None,
            "",
            " about events starting at or after 2023-04-11T00:00:00+00:00",
            176,
            34,
        ),
        (
            True,
            None,
            "2023-04-11T00:00:00+00:00",
            "",
            " about events ending at or before 2023-04-11T00:00:00+00:00",
            24,
            186,
        ),
        (
            False,
            "2023-04-10T00:00:00+00:00",
            "2023-04-11T00:00:00+00:00",
            "",
            " about events starting at or after 2023-04-10T00:00:00+00:00 and ending at or before 2023-04-11T00:00:00+00:00",
            34,
            176,
        ),
    ],
)
def test_delete_beliefs_says_which_beliefs(
    app,
    fresh_db,
    setup_dummy_data_fresh_db,
    with_source,
    start,
    end,
    quantifier,
    period,
    num_deleted,
    num_kept,
):
    """Both the prompt and the final message name the given sources and period.

    Otherwise, deleting the beliefs of one source reads as if the sensor's other beliefs are deleted, too.
    """
    from flexmeasures.cli.data_delete import delete_beliefs

    sensor = fresh_db.session.get(Sensor, setup_dummy_data_fresh_db[0])
    source = fresh_db.session.scalar(select(DataSource).filter_by(name="source1"))
    other_source = DataSource("source2")
    fresh_db.session.add_all(
        TimedBelief(
            event_start=datetime(2023, 4, 10, tzinfo=timezone.utc) + timedelta(hours=t),
            belief_time=datetime(2023, 4, 9, tzinfo=timezone.utc),
            event_value=t,
            sensor=sensor,
            source=other_source,
        )
        for t in range(10)
    )
    fresh_db.session.commit()
    selection = f"beliefs from {source!r}" if with_source else "beliefs"
    selection += f"{period} "
    sensor_id, sensor_repr = sensor.id, repr(sensor)
    options = ["--sensor", str(sensor_id)]
    if with_source:
        options += ["--source", str(source.id)]
    if start:
        options += ["--start", start]
    if end:
        options += ["--end", end]

    result = app.test_cli_runner().invoke(delete_beliefs, options, input="y\n")

    check_command_ran_without_error(result)
    assert (
        f"Delete {quantifier}{num_deleted} {selection}on {sensor_repr}? [y/N]"
        in result.output
    )
    assert f"\n0 {selection}left on {sensor_repr}." in result.output
    assert (
        fresh_db.session.scalar(
            select(func.count())
            .select_from(TimedBelief)
            .where(TimedBelief.sensor_id == sensor_id)
        )
        == num_kept
    )


def test_delete_beliefs_for_asset_says_which_beliefs(
    app, fresh_db, setup_dummy_data_fresh_db
):
    """Given an asset, the messages name the asset, and the source whose beliefs are deleted."""
    from flexmeasures.cli.data_delete import delete_beliefs

    asset = fresh_db.session.get(Sensor, setup_dummy_data_fresh_db[0]).generic_asset
    source = fresh_db.session.scalar(select(DataSource).filter_by(name="source1"))
    asset_repr, source_repr = repr(asset), repr(source)

    result = app.test_cli_runner().invoke(
        delete_beliefs,
        ["--asset", str(asset.id), "--source", str(source.id)],
        input="y\n",
    )

    check_command_ran_without_error(result)
    where = f"on sensors of {asset_repr}"
    assert f"Delete 400 beliefs from {source_repr} {where}? [y/N]" in result.output
    assert f"\n0 beliefs from {source_repr} left {where}." in result.output


@pytest.mark.parametrize(
    "with_offspring, num_deleted, num_kept", [(False, 400, 10), (True, 410, 0)]
)
def test_delete_beliefs_of_child_assets_only_with_offspring(
    app, fresh_db, setup_dummy_data_fresh_db, with_offspring, num_deleted, num_kept
):
    """Without --offspring, the beliefs of child assets are kept, and the prompt does not name the child assets."""
    from flexmeasures.cli.data_delete import delete_beliefs

    asset = fresh_db.session.get(Sensor, setup_dummy_data_fresh_db[0]).generic_asset
    source = fresh_db.session.scalar(select(DataSource).filter_by(name="source1"))
    child_asset = GenericAsset(
        name="child asset",
        generic_asset_type=asset.generic_asset_type,
        parent_asset=asset,
    )
    child_sensor = Sensor(
        "child sensor",
        generic_asset=child_asset,
        event_resolution=timedelta(hours=1),
    )
    fresh_db.session.add_all([child_asset, child_sensor])
    fresh_db.session.add_all(
        TimedBelief(
            event_start=datetime(2023, 4, 10, tzinfo=timezone.utc) + timedelta(hours=t),
            belief_time=datetime(2023, 4, 9, tzinfo=timezone.utc),
            event_value=t,
            sensor=child_sensor,
            source=source,
        )
        for t in range(10)
    )
    fresh_db.session.commit()
    child_sensor_id = child_sensor.id
    options = ["--asset", str(asset.id)]
    if with_offspring:
        options += ["--offspring"]

    result = app.test_cli_runner().invoke(delete_beliefs, options, input="y\n")

    check_command_ran_without_error(result)
    assert f"Delete all {num_deleted} beliefs on sensors of" in result.output
    assert ("child asset" in result.output) == with_offspring
    assert (
        fresh_db.session.scalar(
            select(func.count())
            .select_from(TimedBelief)
            .where(TimedBelief.sensor_id == child_sensor_id)
        )
        == num_kept
    )


def test_delete_beliefs_until_an_end_keeps_events_that_end_later(
    app, fresh_db, setup_dummy_data_fresh_db
):
    """An event of the sensor that is still going on at the given end is kept, also when another sensor has a finer resolution."""
    from flexmeasures.cli.data_delete import delete_beliefs

    sensor = fresh_db.session.get(Sensor, setup_dummy_data_fresh_db[0])
    fresh_db.session.add(
        Sensor(
            "finer sensor",
            generic_asset=sensor.generic_asset,
            event_resolution=timedelta(minutes=15),
        )
    )
    fresh_db.session.commit()
    sensor_id = sensor.id

    # The event from 0:00 to 1:00 is still going on at 0:30.
    result = app.test_cli_runner().invoke(
        delete_beliefs,
        ["--sensor", str(sensor_id), "--end", "2023-04-11T00:30:00+00:00", "--force"],
    )

    check_command_ran_without_error(result)
    assert "Removing 24 beliefs" in result.output
    first_event_kept = fresh_db.session.scalar(
        select(func.min(TimedBelief.event_start)).where(
            TimedBelief.sensor_id == sensor_id
        )
    )
    assert first_event_kept == datetime(2023, 4, 11, tzinfo=timezone.utc)


def test_delete_unchanged_beliefs_when_none_are_unchanged(
    app, fresh_db, setup_dummy_data_fresh_db
):
    """Report no unchanged forecasts or measurements for distinct events."""
    from flexmeasures.cli.data_delete import delete_unchanged_beliefs

    sensor_id = setup_dummy_data_fresh_db[0]
    result = app.test_cli_runner().invoke(
        delete_unchanged_beliefs, ["--sensor", str(sensor_id)]
    )

    check_command_ran_without_error(result)
    assert "0 unchanged beliefs found" in result.output
    assert (
        fresh_db.session.scalar(
            select(func.count())
            .select_from(TimedBelief)
            .where(TimedBelief.sensor_id == sensor_id)
        )
        == 200
    )
