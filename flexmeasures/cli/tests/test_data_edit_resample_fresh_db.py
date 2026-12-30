"""Test that ``flexmeasures edit resample-data`` follows the ``cell-method`` of the sensor."""

from __future__ import annotations

from datetime import timedelta

import pandas as pd
import pytest
from timely_beliefs import BeliefsDataFrame

from flexmeasures import Sensor
from flexmeasures.cli.tests.utils import check_command_ran_without_error
from flexmeasures.data.models.time_series import TimedBelief

START = pd.Timestamp("2026-01-01 10:00+01:00")
VALUES = [4, 8, 6, 2]


@pytest.fixture
def add_hourly_sensor(fresh_db, setup_generic_assets_fresh_db, setup_sources_fresh_db):
    def _add_hourly_sensor(
        cell_method: str | None,
        resolution: timedelta = timedelta(hours=1),
        values: list[float | None] = VALUES,
        **belief_timing,
    ) -> Sensor:
        """Add a sensor with hourly values (None if nothing was recorded), by default all recorded at the same time."""
        sensor = Sensor(
            name=f"sensor with cell method {cell_method}",
            generic_asset=setup_generic_assets_fresh_db["test_battery"],
            unit="kWh",
            event_resolution=resolution,
            timezone="Europe/Amsterdam",
            attributes={"cell-method": cell_method} if cell_method else {},
        )
        fresh_db.session.add(sensor)
        belief_timing = belief_timing or dict(belief_time=START + timedelta(days=1))
        fresh_db.session.add_all(
            TimedBelief(
                sensor=sensor,
                source=setup_sources_fresh_db["Seita"],
                event_start=START + i * timedelta(hours=1),
                event_value=value,
                **belief_timing,
            )
            for i, value in enumerate(values)
            if value is not None
        )
        fresh_db.session.commit()
        return sensor

    return _add_hourly_sensor


def resample(app, sensor: Sensor, event_resolution: str, answer: str | None = None):
    """Run the command, which asks for confirmation if an answer is given."""
    from flexmeasures.cli.data_edit import resample_sensor_data

    args = ["--sensor", sensor.id, "--event-resolution", event_resolution]
    if answer is None:
        args.append("--skip-integrity-check")
    return app.test_cli_runner().invoke(resample_sensor_data, args, input=answer)


def recorded_values(db, sensor_id: int) -> list[float]:
    db.session.expire_all()
    sensor = db.session.get(Sensor, sensor_id)
    return sensor.search_beliefs()["event_value"].tolist()


@pytest.mark.parametrize(
    "cell_method, finer, coarser",
    [
        (None, [4, 4, 8, 8, 6, 6, 2, 2], [6, 4]),
        ("mean", [4, 4, 8, 8, 6, 6, 2, 2], [6, 4]),
        ("sum", [2, 2, 4, 4, 3, 3, 1, 1], [12, 8]),
        ("maximum", [4, 4, 8, 8, 6, 6, 2, 2], [8, 6]),
        ("minimum", [4, 4, 8, 8, 6, 6, 2, 2], [4, 2]),
    ],
)
def test_resample_by_cell_method(
    app, fresh_db, add_hourly_sensor, cell_method, finer, coarser
):
    for event_resolution, expected in (("PT30M", finer), ("PT2H", coarser)):
        sensor = add_hourly_sensor(cell_method)
        sensor.name += event_resolution
        result = resample(app, sensor, event_resolution)
        check_command_ran_without_error(result)
        assert recorded_values(fresh_db, sensor.id) == expected
        assert sensor.event_resolution == pd.Timedelta(event_resolution)


def test_split_meter_readings(app, fresh_db, add_hourly_sensor):
    """Readings that were each recorded at the end of their event, as a meter does, are split."""
    sensor = add_hourly_sensor("sum", belief_horizon=timedelta(0))
    check_command_ran_without_error(resample(app, sensor, "PT30M"))
    assert recorded_values(fresh_db, sensor.id) == [2, 2, 4, 4, 3, 3, 1, 1]


@pytest.mark.parametrize("missing", [None, float("nan")])
@pytest.mark.parametrize("answer", ["y", None])
def test_gaps_stay_gaps(app, fresh_db, add_hourly_sensor, missing, answer):
    """Hours without a reading are not recorded as a total of zero, whether nothing was recorded or a missing value was."""
    sensor = add_hourly_sensor("sum", values=[4, 8, missing, missing, 6, missing])
    result = resample(app, sensor, "PT2H", answer=answer)
    check_command_ran_without_error(result)
    if answer:
        assert "Total before: 18.0\nTotal after: 18.0\n" in result.output
    assert recorded_values(fresh_db, sensor.id) == [12, 6]


def test_instantaneous_readings_keep_their_time(app, fresh_db, add_hourly_sensor):
    """Instants on a sensor with a resolution of zero keep the reading at the start of each new event."""
    sensor = add_hourly_sensor(None, resolution=timedelta(0))
    check_command_ran_without_error(resample(app, sensor, "PT2H"))
    assert recorded_values(fresh_db, sensor.id) == [4, 6]


@pytest.mark.parametrize("resolution", [timedelta(0), timedelta(hours=1)])
def test_instants_keep_a_resolution_of_zero(
    app, fresh_db, add_hourly_sensor, resolution
):
    """Values that stand for an instant cannot be given a resolution other than zero, also if they already had one."""
    sensor = add_hourly_sensor("point", resolution=resolution)
    result = resample(app, sensor, "PT2H")
    assert result.exit_code == 1
    assert "nothing was changed" in result.output
    assert "needs a sensor with a resolution of zero" in result.output
    assert recorded_values(fresh_db, sensor.id) == VALUES
    assert sensor.event_resolution == resolution


@pytest.mark.parametrize(
    "belief_timing",
    [dict(belief_horizon=timedelta(0)), dict(belief_time=START + timedelta(days=1))],
)
def test_give_existing_instants_a_resolution_of_zero(
    app, fresh_db, add_hourly_sensor, belief_timing
):
    """Each reading stays at the start of its event, with the time at which it was recorded, and none are added."""

    def recorded(sensor: Sensor) -> list[tuple]:
        beliefs = sensor.search_beliefs(most_recent_beliefs_only=False)
        return list(
            zip(beliefs.event_starts, beliefs.belief_times, beliefs["event_value"])
        )

    sensor = add_hourly_sensor("point", **belief_timing)
    before = recorded(sensor)
    assert [value for *_, value in before] == VALUES
    check_command_ran_without_error(resample(app, sensor, "PT0M"))
    fresh_db.session.expire_all()
    assert sensor.event_resolution == timedelta(0)
    assert recorded(sensor) == before


def test_give_existing_instants_a_resolution_of_zero_without_filling_gaps(
    app, fresh_db, add_hourly_sensor
):
    """A missing value that was recorded does not turn into the reading before it."""
    sensor = add_hourly_sensor("point", values=[4, float("nan"), None, 2])
    check_command_ran_without_error(resample(app, sensor, "PT0M"))
    assert recorded_values(fresh_db, sensor.id) == [4, 2]


def test_cell_method_point_needs_a_resolution_of_zero(app, fresh_db, add_hourly_sensor):
    """The attribute can only be set to 'point' on a sensor with a resolution of zero, and stays editable on a sensor that has it."""
    from flexmeasures.cli.data_edit import edit_attribute

    def set_cell_method(sensor: Sensor, cell_method: str):
        args = ["--sensor", sensor.id, "--attribute", "cell-method"]
        result = app.test_cli_runner().invoke(
            edit_attribute, args + ["--str", cell_method]
        )
        fresh_db.session.expire_all()
        return result

    hourly = add_hourly_sensor("mean")
    result = set_cell_method(hourly, "point")
    assert result.exit_code == 1
    assert "needs a sensor with a resolution of zero" in result.output
    assert hourly.attributes["cell-method"] == "mean"

    instantaneous = add_hourly_sensor(None, resolution=timedelta(0))
    check_command_ran_without_error(set_cell_method(instantaneous, "point"))
    assert instantaneous.attributes["cell-method"] == "point"

    existing = add_hourly_sensor("point")
    check_command_ran_without_error(set_cell_method(existing, "point"))
    check_command_ran_without_error(set_cell_method(existing, "mean"))
    assert existing.attributes["cell-method"] == "mean"


def test_refuse_what_timely_beliefs_does_not_support(
    app, fresh_db, add_hourly_sensor, monkeypatch
):
    """Rather than recording averages, the command says why it cannot resample, and changes nothing."""

    def resample_events(self, event_resolution, method="mean", **kwargs):
        raise NotImplementedError("Please file a GitHub ticket.")

    monkeypatch.setattr(BeliefsDataFrame, "resample_events", resample_events)
    sensor = add_hourly_sensor("sum")
    result = resample(app, sensor, "PT2H")
    assert result.exit_code == 1
    assert "nothing was changed" in result.output
    assert "'cell-method: sum' asks for the sum" in result.output
    monkeypatch.undo()
    assert recorded_values(fresh_db, sensor.id) == VALUES
    assert sensor.event_resolution == timedelta(hours=1)


@pytest.mark.parametrize("cell_method", ["sum", None])
def test_integrity_check_shows_totals_of_amounts(
    app, fresh_db, add_hourly_sensor, cell_method
):
    """The total should stay the same for a sensor recording amounts, and has no meaning for other sensors."""
    sensor = add_hourly_sensor(cell_method)
    result = resample(app, sensor, "PT2H", answer="n")
    assert "Mean before: 5.0\nMean after:" in result.output
    if cell_method == "sum":
        assert "Total before: 20.0\nTotal after: 20.0\n" in result.output
    else:
        assert "Total" not in result.output
    assert recorded_values(fresh_db, sensor.id) == VALUES
