"""Tests for the graphs drawn for an asset whose sensors_to_show is not set (NULL), or set to no graphs ([])."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
import pytz

from flexmeasures import Sensor
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType


def _make_asset(db, units: tuple[str, ...], sensors_to_show="unset") -> GenericAsset:
    """A public asset (no owner, so no user is needed to check access), with a sensor for each of the given units."""
    asset_type = GenericAssetType(name="test type for suggested graphs")
    db.session.add(asset_type)
    asset = GenericAsset(
        name="Asset with suggested graphs", generic_asset_type=asset_type
    )
    if sensors_to_show != "unset":
        asset.sensors_to_show = sensors_to_show
    db.session.add(asset)
    db.session.flush()
    for i, unit in enumerate(units):
        db.session.add(
            Sensor(
                name=f"suggested sensor {i}",
                unit=unit,
                event_resolution=timedelta(minutes=15),
                generic_asset=asset,
            )
        )
    db.session.flush()
    return asset


def _chart_rows(asset: GenericAsset) -> list[dict]:
    spec = asset.chart(
        include_data=False,
        event_starts_after=datetime(2015, 1, 1, tzinfo=pytz.utc),
        event_ends_before=datetime(2015, 1, 2, tzinfo=pytz.utc),
    )
    return spec.get("vconcat", [])


def _sensor_names_in(row: dict) -> set[str]:
    """The sensor names one chart row lists in its legend domain (whose descriptions also name the asset, which is left out here)."""
    names = set()

    def walk(value):
        if isinstance(value, dict):
            domain = (
                value.get("scale", {}).get("domain")
                if isinstance(value.get("scale"), dict)
                else None
            )
            if value.get("field") == "sensor.description" and domain:
                names.update(
                    name.split(" (")[0] for name in domain if isinstance(name, str)
                )
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(row)
    return {name for name in names if "suggested sensor" in name}


def test_new_asset_has_no_sensors_to_show_set(fresh_db):
    """A new asset leaves sensors_to_show unset (NULL), so it gets suggested graphs rather than no graphs."""
    asset = _make_asset(fresh_db, ("kW",))
    fresh_db.session.expire(asset)
    assert asset.sensors_to_show is None


@pytest.mark.parametrize(
    "units, expected_rows",
    [
        # Two sensors sharing a unit are suggested together, in one graph.
        (("kW", "kW"), [{"suggested sensor 0", "suggested sensor 1"}]),
        # Two sensors with different units are suggested in a graph each.
        (("kW", "EUR/MWh"), [{"suggested sensor 0"}, {"suggested sensor 1"}]),
        # Only the first two sensors are suggested.
        (("kW", "kW", "kW"), [{"suggested sensor 0", "suggested sensor 1"}]),
        (("kW",), [{"suggested sensor 0"}]),
    ],
)
def test_unset_sensors_to_show_draws_the_suggested_graphs(
    fresh_db, units, expected_rows
):
    """Without sensors_to_show, the chart draws the suggested graphs, which validate_sensors_to_show returns in the plots form."""
    asset = _make_asset(fresh_db, units, sensors_to_show=None)

    suggested = asset.validate_sensors_to_show()
    assert all("plots" in graph for graph in suggested)

    rows = _chart_rows(asset)
    assert [_sensor_names_in(row) for row in rows] == expected_rows


def test_unset_sensors_to_show_suggests_nothing_when_asked_not_to(fresh_db):
    """Callers that only want the chosen graphs (such as the sensor status overview) get none."""
    asset = _make_asset(fresh_db, ("kW", "kW"), sensors_to_show=None)
    assert asset.validate_sensors_to_show(suggest_default_sensors=False) == []


def test_empty_sensors_to_show_draws_no_graphs(fresh_db):
    """An explicit [] means no graphs: nothing is suggested in its place."""
    asset = _make_asset(fresh_db, ("kW", "kW"), sensors_to_show=[])

    assert asset.validate_sensors_to_show() == []
    assert _chart_rows(asset) == []


def test_suggested_sensors_to_show_is_stored_form(fresh_db):
    """The UI starts its graph editor from the suggestions, as sensor IDs in the form it saves."""
    asset = _make_asset(fresh_db, ("kW", "EUR/MWh"), sensors_to_show=None)
    sensor_ids = [sensor.id for sensor in asset.sensors]
    assert asset.suggested_sensors_to_show() == [
        {"title": None, "plots": [{"sensors": [sensor_ids[0]]}]},
        {"title": None, "plots": [{"sensors": [sensor_ids[1]]}]},
    ]
