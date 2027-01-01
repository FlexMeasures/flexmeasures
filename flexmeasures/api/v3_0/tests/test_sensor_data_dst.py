"""Reading and writing the data of a daily sensor, over a daylight saving time change."""

from __future__ import annotations

from datetime import timedelta

from flask import url_for
import pandas as pd
import pytest
from sqlalchemy import delete, select
from timely_beliefs import NominalDuration

from flexmeasures import Sensor, User
from flexmeasures.data.models.time_series import TimedBelief
from flexmeasures.data.queries.utils import event_end
from flexmeasures.data.services.data_sources import get_or_create_source

DAYS = pd.date_range("2026-10-20", "2026-11-17", freq="D", tz="Europe/Amsterdam")


@pytest.fixture(scope="module")
def daily_sensor_across_dst_end(db, setup_api_test_data, setup_roles_users) -> Sensor:
    """A daily sensor in Europe/Amsterdam, with a figure for every local day from 20 October to 17 November 2026.

    Daylight saving time ends on 25 October 2026, so that day lasts 25 hours.
    """
    gas_sensor = setup_api_test_data["some gas sensor"]
    sensor = Sensor(
        name="daily earnings",
        unit="EUR",
        event_resolution="P1D",
        timezone="Europe/Amsterdam",
        generic_asset=gas_sensor.generic_asset,
    )
    db.session.add(sensor)
    source = get_or_create_source(
        db.session.get(User, setup_roles_users["Test Supplier User"])
    )
    db.session.add_all(
        [
            TimedBelief(
                sensor=sensor,
                source=source,
                event_start=day,
                belief_horizon=timedelta(0),
                event_value=float(i),
            )
            for i, day in enumerate(DAYS)
        ]
    )
    db.session.flush()
    return sensor


@pytest.mark.parametrize(
    "start, duration, resolution, expected",
    [
        # The case found from Home Assistant: a window opened before the 25-hour day
        (
            "2026-10-20T00:00:00+02:00",
            "P29D",
            "P1D",
            [float(i) for i in range(len(DAYS))],
        ),
        # Same, leaving out the resolution (the sensor's own one is used)
        (
            "2026-10-20T00:00:00+02:00",
            "P29D",
            None,
            [float(i) for i in range(len(DAYS))],
        ),
        # Same window, opened in UTC
        (
            "2026-10-19T22:00:00+00:00",
            "P29D",
            "P1D",
            [float(i) for i in range(len(DAYS))],
        ),
        # A window given in hours (fixed), so the window question is out of the way:
        # 20 October 00:00+02:00 + 697 hours = 18 November 00:00+01:00
        (
            "2026-10-20T00:00:00+02:00",
            "PT697H",
            "P1D",
            [float(i) for i in range(len(DAYS))],
        ),
        # A start off the sensor's calendar: midnight UTC is 02:00 local, a time that 25 October repeats.
        # No day lines up with such a grid, but the request should not fail.
        (
            "2026-10-20T00:00:00+00:00",
            "P29D",
            "P1D",
            [None] * len(DAYS),
        ),
        # Same in spring: 01:00 UTC is 02:00 local, a time that 29 March 2026 skips
        (
            "2026-03-20T01:00:00+00:00",
            "P17D",
            "P1D",
            [None] * 17,
        ),
        # A window that only starts after the change works today (Home Assistant's second request)
        (
            "2026-11-01T00:00:00+01:00",
            "P17D",
            "P1D",
            [float(i) for i in range(12, len(DAYS))],
        ),
    ],
)
@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_get_daily_sensor_data_across_dst_end(
    client,
    daily_sensor_across_dst_end: Sensor,
    requesting_user,
    start,
    duration,
    resolution,
    expected,
):
    """Daily figures on both sides of a DST change come back in one request.

    The days after 25 October start at 00:00+01:00, not at 00:00+02:00,
    so a grid of fixed 24-hour steps from the request's +02:00 start misses every one of them.
    """
    message = {"start": start, "duration": duration, "unit": "EUR"}
    if resolution:
        message["resolution"] = resolution
    response = client.get(
        url_for("SensorAPI:get_data", id=daily_sensor_across_dst_end.id),
        query_string=message,
    )
    print("Server responded with:\n%s" % response.json)
    assert response.status_code == 200
    assert response.json["values"] == expected


@pytest.fixture
def daily_energy_sensor(db, setup_api_test_data) -> Sensor:
    sensor = Sensor(
        name="daily energy",
        unit="kWh",
        event_resolution="P1D",
        timezone="Europe/Amsterdam",
        generic_asset=setup_api_test_data["some gas sensor"].generic_asset,
    )
    db.session.add(sensor)
    db.session.flush()
    yield sensor
    db.session.execute(delete(TimedBelief).filter_by(sensor_id=sensor.id))
    db.session.delete(sensor)
    db.session.flush()


def _post(client, sensor, values, start, duration, unit="kWh"):
    response = client.post(
        url_for("SensorAPI:post_data", id=sensor.id),
        json=dict(values=values, start=start, duration=duration, unit=unit),
    )
    print("Server responded with:\n%s" % response.json)
    return response


def _saved(db, sensor) -> dict[str, float]:
    """The saved values by the local time they start at."""
    beliefs = db.session.scalars(select(TimedBelief).filter_by(sensor_id=sensor.id))
    return {
        pd.Timestamp(b.event_start)
        .tz_convert(sensor.timezone)
        .strftime("%m-%d %H:%M"): pytest.approx(b.event_value)
        for b in sorted(beliefs, key=lambda b: b.event_start)
    }


@pytest.mark.parametrize(
    "start, duration, unit, values, expected",
    [
        # The clocks go forward on 29 March 2026
        ("2026-03-28T00:00+01:00", "P3D", "kWh", [1, 2, 3], [1, 2, 3]),
        # The same period, in time: 71 hours
        ("2026-03-28T00:00+01:00", "PT71H", "kWh", [1, 2, 3], [1, 2, 3]),
        # A start in summer time, for a day that starts at a UTC offset of 1 hour
        ("2026-03-28T01:30+02:00", "P3D", "kWh", [1, 2, 3], [1, 2, 3]),
        # Hours add up to days
        ("2026-03-28T00:00+01:00", "PT71H", "kWh", [1] * 71, [24, 23, 24]),
        # A value for all days together is divided over them
        ("2026-03-28T00:00+01:00", "P3D", "kWh", [6], [2, 2, 2]),
    ],
)
@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_post_daily_sensor_data_across_dst_start(
    db,
    client,
    daily_energy_sensor,
    requesting_user,
    start,
    duration,
    unit,
    values,
    expected,
):
    """Each day's value is saved at its local midnight, however long the days take."""
    daily_energy_sensor.attributes = {"cell-method": "sum"}
    response = _post(client, daily_energy_sensor, values, start, duration, unit)
    assert response.status_code == 200
    assert _saved(db, daily_energy_sensor) == {
        f"{day} 00:00": value
        for day, value in zip(("03-28", "03-29", "03-30"), expected)
    }


@pytest.mark.parametrize("duration", ["P3D", "PT71H"])
@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_energy_per_day_becomes_power_by_the_length_of_each_day(
    db, client, daily_energy_sensor, requesting_user, duration
):
    daily_energy_sensor.unit = "kW"
    response = _post(
        client,
        daily_energy_sensor,
        [24, 23, 24],
        "2026-03-28T00:00+01:00",
        duration,
        "kWh",
    )
    assert response.status_code == 200
    assert list(_saved(db, daily_energy_sensor).values()) == [1, 1, 1]


@pytest.mark.parametrize(
    "event_resolution, duration, exp_duration, exp_number_of_values",
    [
        # Three days of which one has 23 hours
        (NominalDuration(days=1), "P3D", "P3D", 3),
        (NominalDuration(days=1), "PT71H", "PT71H", 3),
        # A day counts as 24 hours if the sensor does not record per day
        (timedelta(hours=1), "P3D", "PT72H", 72),
        (timedelta(hours=1), "P1M", "P1M", 31 * 24),
    ],
)
@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_get_data_for_a_duration_across_a_clock_change(
    db,
    client,
    daily_energy_sensor,
    requesting_user,
    event_resolution,
    duration,
    exp_duration,
    exp_number_of_values,
):
    daily_energy_sensor.event_resolution = event_resolution
    db.session.flush()
    response = client.get(
        url_for("SensorAPI:get_data", id=daily_energy_sensor.id),
        query_string=dict(
            start="2026-03-28T00:00+01:00", duration=duration, unit="kWh"
        ),
    )
    assert response.status_code == 200
    assert response.json["duration"] == exp_duration
    assert len(response.json["values"]) == exp_number_of_values


@pytest.mark.parametrize(
    "duration, exp_status", [("PT24H", 200), ("PT48H", 422), ("PT23H", 422)]
)
@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_24_hours_only_make_a_day_if_that_day_lasts_24_hours(
    client, daily_energy_sensor, requesting_user, duration, exp_status
):
    response = _post(
        client, daily_energy_sensor, [1], "2026-03-28T00:00+01:00", duration
    )
    assert response.status_code == exp_status
    response = _post(
        client, daily_energy_sensor, [1], "2026-03-29T00:00+01:00", duration
    )
    assert response.status_code == (200 if duration == "PT23H" else 422)


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_a_sensor_per_24_hours_drifts_from_midnight(
    db, client, daily_energy_sensor, requesting_user
):
    """PT24H is an amount of time, so this is not a daily sensor."""
    daily_energy_sensor.event_resolution = timedelta(hours=24)
    db.session.flush()
    response = _post(
        client, daily_energy_sensor, [1, 2], "2026-03-29T00:00+01:00", "PT48H"
    )
    assert response.status_code == 200
    assert _saved(db, daily_energy_sensor) == {"03-29 00:00": 1, "03-30 01:00": 2}


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_monthly_sensor_data(db, client, daily_energy_sensor, requesting_user):
    daily_energy_sensor.event_resolution = NominalDuration(months=1)
    daily_energy_sensor.unit = "kW"
    db.session.flush()
    response = _post(
        client, daily_energy_sensor, [744, 672, 743], "2026-01-01T00:00+01:00", "P3M"
    )
    assert response.status_code == 200
    assert _saved(db, daily_energy_sensor) == {
        "01-01 00:00": 1,
        "02-01 00:00": 1,
        "03-01 00:00": 1,
    }
    response = client.get(
        url_for("SensorAPI:get_data", id=daily_energy_sensor.id),
        query_string=dict(
            start="2026-01-01T00:00+01:00", duration="PT2159H", unit="kWh"
        ),
    )
    print("Server responded with:\n%s" % response.json)
    # The clocks go forward in March
    assert response.json["values"] == pytest.approx([744, 672, 743])
    assert response.json["resolution"] == "P1M"
    # What was posted can be read back with the same start and duration
    response = client.get(
        url_for("SensorAPI:get_data", id=daily_energy_sensor.id),
        query_string=dict(start="2026-01-01T00:00+01:00", duration="P3M", unit="kWh"),
    )
    assert response.json["values"] == pytest.approx([744, 672, 743])
    assert response.json["duration"] == "P3M"
    # Statistics find the end of the month on the calendar, too
    response = client.get(url_for("SensorAPI:get_stats", id=daily_energy_sensor.id))
    (stats,) = [s for name, s in response.json.items() if name != "all_sources"][:1]
    assert stats["Last event end"] == "2026-04-01T00:00:00+02:00"

    # The status measures the age of the data in time
    response = client.get(url_for("SensorAPI:get_status", id=daily_energy_sensor.id))
    assert response.status_code == 200
    (status,) = response.json["sensors_data"]
    assert status["resolution"] == "P1M"
    assert status["stale"]
    assert "should not be more than 2 months old" in status["reason"]

    # Daily values cannot be told from a number of months
    response = _post(
        client, daily_energy_sensor, [1] * 30, "2026-04-01T00:00+02:00", "P1M"
    )
    assert response.status_code == 422
    assert "rather than in months or years" in str(response.json)


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_delete_data_up_to_the_end_of_a_short_day(
    db, client, daily_energy_sensor, requesting_user
):
    """The day the clocks go forward ends at midnight, 23 hours after it starts."""
    _post(client, daily_energy_sensor, [1, 2, 3], "2026-03-28T00:00+01:00", "P3D")
    response = client.delete(
        url_for("SensorAPI:delete_data", id=daily_energy_sensor.id),
        json=dict(start="2026-03-28T00:00+01:00", end="2026-03-30T00:00+02:00"),
    )
    assert response.status_code == 204
    assert _saved(db, daily_energy_sensor) == {"03-30 00:00": 3}


def test_event_end_in_a_query_over_sensors(db, daily_energy_sensor, setup_sources):
    """The database finds the end of each event on the calendar of its own sensor, and leaves 24 hours alone."""
    fixed_sensor = Sensor(
        name="energy per 24 hours",
        unit="kWh",
        event_resolution=timedelta(hours=24),
        timezone="Europe/Amsterdam",
        generic_asset=daily_energy_sensor.generic_asset,
    )
    db.session.add(fixed_sensor)
    start = pd.Timestamp("2026-03-29", tz="Europe/Amsterdam")
    db.session.add_all(
        TimedBelief(
            sensor=sensor,
            source=setup_sources["Seita"],
            event_start=start,
            belief_horizon=timedelta(0),
            event_value=1.0,
        )
        for sensor in (daily_energy_sensor, fixed_sensor)
    )
    db.session.flush()
    ends = dict(
        db.session.execute(
            select(Sensor.name, event_end(TimedBelief.event_start, Sensor))
            .join(TimedBelief, TimedBelief.sensor_id == Sensor.id)
            .filter(Sensor.id.in_([daily_energy_sensor.id, fixed_sensor.id]))
        ).all()
    )
    assert ends["daily energy"] == pd.Timestamp("2026-03-30T00:00+02:00")
    assert ends["energy per 24 hours"] == pd.Timestamp("2026-03-30T01:00+02:00")
    assert daily_energy_sensor.timerange["end"] == pd.Timestamp(
        "2026-03-30T00:00+02:00"
    )
    assert fixed_sensor.timerange["end"] == pd.Timestamp("2026-03-30T01:00+02:00")
