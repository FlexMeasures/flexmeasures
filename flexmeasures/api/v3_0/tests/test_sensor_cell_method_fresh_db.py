"""Test that ``cell-method: point`` (each value stands for an instant) needs a sensor with a resolution of zero."""

from __future__ import annotations

from datetime import timedelta

from flask import url_for
import pytest

from flexmeasures import Sensor

ADMIN = pytest.mark.parametrize(
    "requesting_user", ["test_admin_user@seita.nl"], indirect=True
)
MESSAGE = "needs a sensor with a resolution of zero"


@pytest.fixture
def asset_id(setup_api_fresh_test_data) -> int:
    return setup_api_fresh_test_data["some gas sensor"].generic_asset_id


def post_sensor(client, asset_id: int, resolution: str, cell_method: str):
    return client.post(
        url_for("SensorAPI:post"),
        json={
            "name": f"{cell_method} per {resolution}",
            "event_resolution": resolution,
            "unit": "°C",
            "generic_asset_id": asset_id,
            "attributes": {"cell-method": cell_method},
        },
    )


@ADMIN
@pytest.mark.parametrize(
    "resolution, cell_method, expected_status",
    [
        ("PT0M", "point", 201),
        ("PT15M", "mean", 201),
        ("PT15M", "point", 422),
        ("P1D", "point", 422),
    ],
)
def test_add_sensor(
    client, asset_id, requesting_user, resolution, cell_method, expected_status
):
    response = post_sensor(client, asset_id, resolution, cell_method)
    assert response.status_code == expected_status, response.json
    if expected_status == 422:
        (message,) = response.json["message"]["json"]["attributes"]
        assert MESSAGE in message


@ADMIN
def test_unknown_interpolation_is_refused(client, asset_id, requesting_user):
    """A wrong value gets a message that lists the right ones, rather than a server error."""
    response = client.post(
        url_for("SensorAPI:post"),
        json={
            "name": "wobbly",
            "event_resolution": "PT15M",
            "unit": "°C",
            "generic_asset_id": asset_id,
            "attributes": {"interpolate": "wobbly"},
        },
    )
    assert response.status_code == 422, response.json
    (message,) = response.json["message"]["json"]["attributes"]
    assert "Unknown value for 'interpolate' ('wobbly'): use one of" in message
    assert "monotone" in message


@ADMIN
def test_edit_sensor(client, fresh_db, asset_id, requesting_user):
    """Neither the attribute nor the resolution can be changed into the combination, on their own or together."""

    def patch(sensor_id: int, **fields):
        response = client.patch(url_for("SensorAPI:patch", id=sensor_id), json=fields)
        fresh_db.session.expire_all()
        return response

    point = {"cell-method": "point"}
    average = post_sensor(client, asset_id, "PT15M", "mean").json["id"]
    instant = post_sensor(client, asset_id, "PT0M", "point").json["id"]

    response = patch(average, name="renamed", attributes=point)
    assert response.status_code == 422, response.json
    assert MESSAGE in response.json["message"]["json"]["attributes"][0]
    sensor = fresh_db.session.get(Sensor, average)
    assert sensor.attributes == {"cell-method": "mean"}
    assert sensor.name != "renamed", "nothing of a refused update is saved"

    response = patch(instant, event_resolution="PT15M")
    assert response.status_code == 422, response.json
    assert MESSAGE in response.json["message"]["json"]["event_resolution"][0]

    # Changing both at once is fine if the result is
    response = patch(average, event_resolution="PT0M", attributes=point)
    assert response.status_code == 200, response.json
    response = patch(
        instant, event_resolution="PT15M", attributes={"cell-method": "mean"}
    )
    assert response.status_code == 200, response.json


@ADMIN
def test_existing_sensor_keeps_working(
    client, fresh_db, asset_id, requesting_user, caplog
):
    """A sensor that already combined the two can still be edited (the sensor page sends all attributes along) and posted to."""
    sensor = Sensor(
        name="existing",
        generic_asset_id=asset_id,
        unit="°C",
        event_resolution=timedelta(hours=1),
        attributes={"cell-method": "point"},
    )
    fresh_db.session.add(sensor)
    fresh_db.session.commit()

    response = client.patch(
        url_for("SensorAPI:patch", id=sensor.id),
        json={
            "event_resolution": "PT1H",
            "attributes": {"cell-method": "point", "note": "roof"},
        },
    )
    assert response.status_code == 200, response.json

    response = client.post(
        url_for("SensorAPI:post_data", id=sensor.id),
        json={
            "values": [1, 6, 1, 4],
            "start": "2026-01-01T00:00:00+01:00",
            "duration": "PT1H",
            "unit": "°C",
        },
    )
    assert response.status_code == 200, response.json
    assert "no longer allowed for new sensors" in caplog.text
    fresh_db.session.expire_all()
    assert sensor.search_beliefs()["event_value"].tolist() == [4]
