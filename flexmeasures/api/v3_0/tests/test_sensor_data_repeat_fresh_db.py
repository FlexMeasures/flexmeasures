"""Test that posting values to repeat saves exactly what a dry run of the same request says it would save."""

from __future__ import annotations

from datetime import timedelta

from flask import url_for
import pandas as pd
import pytest
from sqlalchemy import select

from flexmeasures import Sensor
from flexmeasures.data.models.time_series import TimedBelief


@pytest.mark.parametrize(
    "tz, body, factor",
    [
        # A pattern with a gap across the fall-back night, in the sensor's unit and in another one.
        (
            "Europe/Amsterdam",
            dict(
                start="2026-10-23T00:00+02:00",
                duration="PT6H",
                values=[10, 11, 12, None, 14, 15],
                unit="kWh",
                repeat="daily",
                until="2026-10-26",
            ),
            1,
        ),
        (
            "Europe/Amsterdam",
            dict(
                start="2026-10-23T00:00+02:00",
                duration="PT6H",
                values=[10, 11, 12, None, 14, 15],
                unit="MWh",
                repeat="daily",
                until="2026-10-26",
            ),
            1,  # the dry run gives the values in the sensor's unit, too
        ),
        # A Saturday pattern on workdays: the pattern itself is not saved.
        (
            "Europe/Amsterdam",
            dict(
                start="2026-10-24T06:00+02:00",
                duration="PT2H",
                values=[80, 90],
                unit="kWh",
                repeat="workdays",
                until="2026-10-28",
            ),
            1,
        ),
        # Hourly values on Lord Howe Island, with an extra event overlapping its neighbour in the fall-back night.
        (
            "Australia/Lord_Howe",
            dict(
                start="2026-04-04T00:00+11:00",
                duration="P1D",
                values=list(range(24)),
                unit="kWh",
                repeat="daily",
                until="2026-04-05",
            ),
            1,
        ),
    ],
)
@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_post_repeated_values_as_dry_run_says(
    client, fresh_db, setup_api_fresh_test_data, requesting_user, tz, body, factor
):
    sensor = Sensor(
        name="soc minima",
        unit="kWh",
        event_resolution=timedelta(hours=1),
        timezone=tz,
        generic_asset=setup_api_fresh_test_data["some gas sensor"].generic_asset,
    )
    fresh_db.session.add(sensor)
    fresh_db.session.commit()
    url = url_for("SensorAPI:post_data", id=sensor.id)

    dry_run = client.post(url, json={**body, "dry-run": True})
    assert dry_run.status_code == 200
    response = client.post(url, json=body)
    assert response.status_code == 200
    # The report comes with the saved values too, and says the same.
    assert response.json["report"] == dry_run.json["report"]
    assert {chunk["unit"] for chunk in dry_run.json["data"]} == {"kWh"}

    previewed = pd.concat(
        [
            pd.Series(
                chunk["values"],
                index=pd.date_range(
                    pd.Timestamp(chunk["start"]),
                    periods=len(chunk["values"]),
                    freq="h",
                ),
                dtype=float,
            )
            for chunk in dry_run.json["data"]
        ]
    ).dropna()
    beliefs = fresh_db.session.scalars(
        select(TimedBelief).filter(TimedBelief.sensor_id == sensor.id)
    ).all()
    saved = pd.Series(
        {pd.Timestamp(b.event_start): b.event_value for b in beliefs}, dtype=float
    ).sort_index()
    assert len(saved) == dry_run.json["report"]["n-values"]
    assert saved.index.equals(previewed.index.tz_convert("UTC").sort_values())
    # Unit conversion may round the last digit, depending on the conversions pint has cached before.
    assert list(saved.values) == pytest.approx(
        list(previewed.sort_index().values * factor)
    )


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_repeat_after_splitting_by_cell_method(
    client, fresh_db, setup_api_fresh_test_data, requesting_user
):
    """An hourly 4 kWh posted to a quarter-hourly meter (``cell-method: sum``) is split into 1 kWh per quarter-hour before it is repeated, in a dry run as in what is saved."""
    sensor = Sensor(
        name="meter",
        unit="kWh",
        event_resolution=timedelta(minutes=15),
        timezone="Europe/Amsterdam",
        attributes={"cell-method": "sum"},
        generic_asset=setup_api_fresh_test_data["some gas sensor"].generic_asset,
    )
    fresh_db.session.add(sensor)
    fresh_db.session.commit()
    url = url_for("SensorAPI:post_data", id=sensor.id)
    body = dict(
        start="2026-11-02T06:00+01:00",
        duration="PT1H",
        values=[4],
        unit="kWh",
        repeat="daily",
        until="2026-11-03",
    )

    dry_run = client.post(url, json={**body, "dry-run": True})
    assert dry_run.status_code == 200
    previewed = [v for chunk in dry_run.json["data"] for v in chunk["values"]]
    assert [v for v in previewed if v is not None] == [1] * 8
    assert dry_run.json["data"][0]["unit"] == "kWh"

    response = client.post(url, json=body)
    assert response.status_code == 200
    beliefs = fresh_db.session.scalars(
        select(TimedBelief).filter(TimedBelief.sensor_id == sensor.id)
    ).all()
    assert sorted(b.event_value for b in beliefs) == [1] * 8


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_dry_run_sums_finer_values_by_cell_method(
    client, fresh_db, setup_api_fresh_test_data, requesting_user
):
    """Quarter-hourly kWh posted to an hourly meter (``cell-method: sum``) show in a dry run as the hourly sums that would be saved."""
    sensor = Sensor(
        name="hourly meter",
        unit="kWh",
        event_resolution=timedelta(hours=1),
        timezone="Europe/Amsterdam",
        attributes={"cell-method": "sum"},
        generic_asset=setup_api_fresh_test_data["some gas sensor"].generic_asset,
    )
    fresh_db.session.add(sensor)
    fresh_db.session.commit()
    url = url_for("SensorAPI:post_data", id=sensor.id)
    body = dict(
        start="2026-11-02T06:00+01:00",
        duration="PT2H",
        values=[1, 1, 1, 1, 2, 2, 2, 2],
        unit="kWh",
    )

    dry_run = client.post(url, json={**body, "dry-run": True})
    assert dry_run.status_code == 200
    assert dry_run.json["data"] == [
        dict(
            start="2026-11-02T06:00:00+01:00",
            duration="PT2H",
            values=[4, 8],
            unit="kWh",
        )
    ]

    response = client.post(url, json=body)
    assert response.status_code == 200
    beliefs = fresh_db.session.scalars(
        select(TimedBelief).filter(TimedBelief.sensor_id == sensor.id)
    ).all()
    assert sorted(b.event_value for b in beliefs) == [4, 8]
