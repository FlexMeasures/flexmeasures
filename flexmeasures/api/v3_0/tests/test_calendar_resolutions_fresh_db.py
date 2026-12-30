"""Sensors that record values per calendar month or year (or day), from their creation to getting their data."""

from __future__ import annotations

from datetime import timedelta
import io

from flask import url_for
import pandas as pd
import pytest
from timely_beliefs import NominalDuration

from flexmeasures import Sensor
from flexmeasures.data.models.time_series import TimedBelief

ADMIN = pytest.mark.parametrize(
    "requesting_user", ["test_admin_user@seita.nl"], indirect=True
)
TIMEZONE = "Europe/Amsterdam"


@pytest.fixture
def add_sensor(client, fresh_db, setup_api_fresh_test_data, requesting_user):
    """Create a sensor through the API."""
    asset_id = setup_api_fresh_test_data["some gas sensor"].generic_asset_id

    def add(resolution: str, unit: str = "kWh", **attributes) -> Sensor:
        response = client.post(
            url_for("SensorAPI:post"),
            json={
                "name": f"meter per {resolution}",
                "event_resolution": resolution,
                "unit": unit,
                "timezone": TIMEZONE,
                "generic_asset_id": asset_id,
                "attributes": attributes,
            },
        )
        assert response.status_code == 201, response.json
        assert response.json["event_resolution"] == resolution
        # As it is loaded from the database
        fresh_db.session.expire_all()
        return fresh_db.session.get(Sensor, response.json["id"])

    return add


def _post(client, sensor: Sensor, **message):
    return client.post(
        url_for("SensorAPI:post_data", id=sensor.id),
        json={"unit": sensor.unit, **message},
    )


def _get(client, sensor: Sensor, **message):
    response = client.get(
        url_for("SensorAPI:get_data", id=sensor.id),
        query_string={"unit": sensor.unit, **message},
    )
    assert response.status_code == 200, response.json
    return response.json


def _stored(sensor: Sensor) -> dict[str, float]:
    bdf = sensor.search_beliefs()
    return {
        start.tz_convert(sensor.timezone).isoformat(): value
        for start, value in zip(bdf.event_starts, bdf["event_value"])
    }


@ADMIN
@pytest.mark.parametrize(
    "resolution, loaded",
    [
        ("P1M", NominalDuration(months=1)),
        ("P3M", NominalDuration(months=3)),
        ("P1Y", NominalDuration(months=12)),
        ("P1D", NominalDuration(days=1)),
        ("PT24H", timedelta(hours=24)),
        ("PT15M", timedelta(minutes=15)),
    ],
)
def test_sensor_resolution_is_kept(client, add_sensor, resolution, loaded):
    """A resolution comes back from the database as it was given, also on the sensor page and the status page."""
    sensor = add_sensor(resolution)
    assert sensor.event_resolution == loaded
    response = client.get(url_for("SensorAPI:fetch_one", id=sensor.id))
    assert response.json["event_resolution"] == resolution
    response = client.get(url_for("SensorAPI:get_status", id=sensor.id))
    assert response.status_code == 200, response.json
    assert {s["resolution"] for s in response.json["sensors_data"]} <= {resolution}


@ADMIN
@pytest.mark.parametrize("resolution", ["P2M", "P6M", "P1M1D", "P1Y6M"])
def test_other_calendar_periods_are_refused(
    client, setup_api_fresh_test_data, requesting_user, resolution
):
    response = client.post(
        url_for("SensorAPI:post"),
        json={
            "name": "meter",
            "event_resolution": resolution,
            "unit": "kWh",
            "generic_asset_id": setup_api_fresh_test_data[
                "some gas sensor"
            ].generic_asset_id,
        },
    )
    assert response.status_code == 422
    assert "only supports a resolution of P1M, P3M or a whole number of years" in str(
        response.json
    )


@ADMIN
@pytest.mark.parametrize("duration", ["P3M", "PT2159H"])
def test_post_and_get_values_per_month(client, add_sensor, duration):
    """January, February and March 2026 together last 90 days, minus the hour that the clocks skip on 29 March.

    Which months a duration such as P3M covers when getting data is up to PR #2506, so ask in hours here.
    """
    sensor = add_sensor("P1M")
    start = "2026-01-01T00:00:00+01:00"
    response = _post(
        client, sensor, start=start, duration=duration, values=[310, 280, 300]
    )
    assert response.status_code == 200, response.json
    assert _stored(sensor) == {
        "2026-01-01T00:00:00+01:00": 310,
        "2026-02-01T00:00:00+01:00": 280,
        "2026-03-01T00:00:00+01:00": 300,
    }

    data = _get(client, sensor, start=start, duration="PT2159H")
    assert data["values"] == [310, 280, 300]
    assert data["resolution"] == "P1M"
    assert data["duration"] == "PT2159H"

    # Per year, months weigh in by their number of days
    data = _get(client, sensor, start=start, duration="P1Y", resolution="P1Y")
    assert data["resolution"] == "P1Y"
    assert data["values"] == [
        pytest.approx((31 * 310 + 28 * 280 + 31 * 300) / (31 + 28 + 31))
    ]

    # Per day, each day has the value of its month
    data = _get(client, sensor, start=start, duration="PT2159H", resolution="P1D")
    assert data["values"] == [310] * 31 + [280] * 28 + [300] * 31


@ADMIN
@pytest.mark.parametrize(
    "values, duration, unit, stored",
    [
        # A year is split over its months, in equal parts
        ([12], "P1Y", "kWh", {1: 1, 2: 1, 3: 1, 12: 1}),
        # Two quarters
        ([90, 91], "P6M", "kWh", {1: 30, 2: 30, 3: 30, 4: 91 / 3, 6: 91 / 3}),
        # Days and hours are summed per month
        ([1] * 59, "P59D", "kWh", {1: 31, 2: 28}),
        ([1] * 59 * 24, "PT1416H", "kWh", {1: 31 * 24, 2: 28 * 24}),
        # Another unit
        ([1] * 59 * 24, "P59D", "MWh", {1: 31 * 24000, 2: 28 * 24000}),
    ],
)
def test_post_values_at_another_resolution(
    client, add_sensor, values, duration, unit, stored
):
    sensor = add_sensor("P1M", **{"cell-method": "sum"})
    message = dict(
        start="2026-01-01T00:00:00+01:00", duration=duration, values=values, unit=unit
    )
    dry_run = _post(client, sensor, **message, **{"dry-run": True})
    assert dry_run.status_code == 200, dry_run.json
    response = _post(client, sensor, **message)
    assert response.status_code == 200, response.json
    found = {pd.Timestamp(k).month: v for k, v in _stored(sensor).items()}
    assert {month: found[month] for month in stored} == pytest.approx(stored, rel=2e-3)
    if unit == "kWh":
        assert sum(found.values()) == pytest.approx(sum(values))
    previewed = [v for series in dry_run.json["data"] for v in series["values"]]
    assert previewed == pytest.approx(list(found.values()))


@ADMIN
@pytest.mark.parametrize(
    "message, error",
    [
        (dict(duration="P14D", values=[1, 2]), "incompatible"),
        (
            dict(duration="P1M", values=[1], repeat="daily", until="2026-03-01"),
            "cannot be repeated",
        ),
    ],
)
def test_refused_values_per_month(client, add_sensor, message, error):
    sensor = add_sensor("P1M")
    response = _post(client, sensor, start="2026-01-01T00:00:00+01:00", **message)
    assert response.status_code == 422, response.json
    assert error in str(response.json)


@ADMIN
@pytest.mark.parametrize(
    "resolution, rows",
    [
        ("P1M", ["2026-01-01,1", "2026-02-01,2", "2026-03-01,3", "2026-04-01,4"]),
        ("P1M", ["2026-01-01,1", "2026-02-01,2"]),
        ("P1M", ["2026-01-01,1"]),
        # May is missing
        ("P1M", ["2026-03-01,1", "2026-04-01,2", "2026-06-01,3", "2026-07-01,4"]),
        ("P1Y", ["2024-01-01,1", "2025-01-01,2", "2026-01-01,3"]),
        # Around the 23-hour day of 29 March
        ("P1D", ["2026-03-28,1", "2026-03-29,2", "2026-03-30,3", "2026-03-31,4"]),
    ],
)
def test_upload_file_per_calendar_period(client, add_sensor, resolution, rows):
    sensor = add_sensor(resolution)
    csv_content = "\n".join(["event_start,event_value", *rows])
    response = client.post(
        url_for("SensorAPI:upload_data", id=sensor.id),
        data={"uploaded-files": (io.BytesIO(csv_content.encode()), "bills.csv")},
        content_type="multipart/form-data",
    )
    assert response.status_code == 200, response.json
    assert {start[:10]: value for start, value in _stored(sensor).items()} == {
        row.split(",")[0]: float(row.split(",")[1]) for row in rows
    }
    assert all("T00:00:00" in start for start in _stored(sensor))


@ADMIN
def test_stats_charts_and_deletion_per_month(client, add_sensor):
    sensor = add_sensor("P1M")
    start = "2026-01-01T00:00:00+01:00"
    response = _post(client, sensor, start=start, duration="P3M", values=[1, 2, 3])
    assert response.status_code == 200, response.json

    stats = client.get(url_for("SensorAPI:get_stats", id=sensor.id)).json
    del stats["status"]
    assert {s["Last event end"] for s in stats.values()} == {
        "2026-04-01T00:00:00+02:00"
    }
    assert sensor.timerange["end"] == pd.Timestamp("2026-04-01", tz=TIMEZONE)

    window = {
        "event_starts_after": start,
        "event_ends_before": "2026-04-01T00:00+02:00",
    }
    for path in ("chart", "chart_data"):
        response = client.get(
            f"/api/dev/sensor/{sensor.id}/{path}", query_string=window
        )
        assert response.status_code == 200, response.json
    assert len(response.json) == 3
    page = client.get(f"/sensors/{sensor.id}")
    assert page.status_code == 200
    assert b"<td>P1M</td>" in page.data

    # Only the events that end by the given moment are deleted
    response = client.delete(
        url_for("SensorAPI:delete_data", id=sensor.id),
        json={"end": "2026-03-31T00:00:00+02:00"},
    )
    assert response.status_code in (200, 204)
    assert list(_stored(sensor)) == ["2026-03-01T00:00:00+01:00"]


@ADMIN
def test_energy_per_month_is_converted_to_power(client, add_sensor):
    """The average power depends on how long each month lasts."""
    sensor = add_sensor("P1M", unit="kW")
    response = _post(
        client,
        sensor,
        start="2026-01-01T00:00:00+01:00",
        duration="P2M",
        values=[31 * 24, 28 * 24],
        unit="kWh",
    )
    assert response.status_code == 200, response.json
    assert list(_stored(sensor).values()) == pytest.approx([1, 1])


@ADMIN
def test_scheduling_and_forecasting_per_month_is_refused(client, add_sensor):
    sensor = add_sensor("P1M", unit="kW")
    for endpoint, message in (
        (
            "SensorAPI:trigger_schedule",
            {"start": "2026-01-01T00:00:00+01:00", "flex-model": {"soc-at-start": 1}},
        ),
        ("SensorAPI:trigger_forecast", {}),
    ):
        response = client.post(url_for(endpoint, id=sensor.id), json=message)
        assert response.status_code == 422, response.json
        assert "is not supported for sensors that record values per" in str(
            response.json
        )


@ADMIN
def test_data_sources_in_a_window_per_month(client, add_sensor):
    """The time filters step through the calendar, too."""
    sensor = add_sensor("P1M")
    start = "2026-01-01T00:00:00+01:00"
    assert (
        _post(client, sensor, start=start, duration="P1M", values=[1]).status_code
        == 200
    )
    end = pd.Timestamp("2026-02-01", tz=TIMEZONE)
    assert sensor.search_data_sources(event_ends_before=end)
    assert not sensor.search_data_sources(event_ends_before=end - timedelta(hours=1))
    assert sensor.search_data_sources(event_ends_after=end - timedelta(hours=1))
    assert not sensor.search_data_sources(event_ends_after=end)
    assert TimedBelief.search(sensor, event_ends_before=end).event_ends[0] == end


@ADMIN
@pytest.mark.parametrize("resolution, status_code", [("P1D", 202), ("P1M", 422)])
def test_scheduling_a_device_that_records_per_month_is_refused(
    client, setup_api_fresh_test_data, add_sensor, resolution, status_code
):
    """The same goes for a device in the flex-model of an asset."""
    device = add_sensor(resolution, unit="kW")
    response = client.post(
        url_for("AssetAPI:trigger_schedule", id=device.generic_asset_id),
        json={
            "start": "2026-01-01T00:00:00+01:00",
            "duration": "PT48H",
            # Sensor IDs start over in each test, so do not get the job of another test
            "force-new-job-creation": True,
            "flex-model": [
                {
                    "sensor": device.id,
                    "soc-at-start": "1 kWh",
                    "soc-max": "10 kWh",
                    "power-capacity": "2 kW",
                }
            ],
            "flex-context": {
                "consumption-price": "1 EUR/kWh",
                "site-power-capacity": "1 MW",
            },
        },
    )
    assert response.status_code == status_code, response.json


@ADMIN
@pytest.mark.parametrize(
    "resolution, duration, expected_status_with_data",
    [("PT1H", "PT2H", 200), ("P1D", "P2D", 422), ("P1M", "P2M", 422)],
)
def test_timezone_is_fixed_once_there_is_data_per_calendar_period(
    client, fresh_db, add_sensor, resolution, duration, expected_status_with_data
):
    """The timezone can change while a sensor is empty, but not once it has data per day or month, which would then not be found."""
    sensor = add_sensor(resolution)

    def patch(**fields):
        response = client.patch(url_for("SensorAPI:patch", id=sensor.id), json=fields)
        fresh_db.session.expire_all()
        return response

    assert patch(timezone="Asia/Tokyo").status_code == 200
    assert patch(timezone=TIMEZONE).status_code == 200
    values = dict(start="2026-01-01T00:00:00+01:00", duration=duration)
    assert _post(client, sensor, values=[1, 2], **values).status_code == 200

    response = patch(name="renamed", timezone="Asia/Tokyo")

    assert response.status_code == expected_status_with_data, response.json
    if expected_status_with_data == 200:
        assert sensor.timezone == "Asia/Tokyo"
        return
    (message,) = response.json["message"]["json"]["timezone"]
    assert "cannot be changed from Europe/Amsterdam to Asia/Tokyo" in message
    assert sensor.timezone == TIMEZONE
    assert sensor.name != "renamed", "nothing of a refused update is saved"
    assert _get(client, sensor, **values)["values"] == [1, 2]
    # Other fields can still be edited, also when the same timezone is sent along, as the sensor page does
    assert patch(name="renamed", timezone=TIMEZONE).status_code == 200
    assert sensor.name == "renamed"
