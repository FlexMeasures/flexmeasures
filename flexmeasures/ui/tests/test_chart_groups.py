"""The subplot structure of an asset's chart, which the graphs page gets when it loads, and again after its graphs were edited."""

from __future__ import annotations

import json
import re
from datetime import timedelta

import pytest
from flask import url_for

from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.models.time_series import Sensor


@pytest.fixture
def battery_with_flex_config(db, setup_accounts, setup_generic_asset_types):
    """A battery whose flex-model holds fixed values and a sensor reference, and a battery of another organisation."""
    battery_type = setup_generic_asset_types["battery"]
    battery = GenericAsset(
        name="chart groups battery",
        generic_asset_type=battery_type,
        owner=setup_accounts["Prosumer"],
        flex_context={"site-consumption-capacity": "50 kW"},
    )
    foreign_battery = GenericAsset(
        name="chart groups foreign battery",
        generic_asset_type=battery_type,
        owner=setup_accounts["Supplier"],
        flex_model={"soc-max": "123 kWh"},
    )
    soc, soc_maxima, power, other_power = [
        Sensor(
            name=name,
            generic_asset=battery,
            event_resolution=timedelta(minutes=15),
            unit=unit,
        )
        for name, unit in [
            ("state of charge", "kWh"),
            ("highest state of charge", "kWh"),
            ("power", "kW"),
            ("other power", "kW"),
        ]
    ]
    assets = [battery, foreign_battery]
    sensors = [soc, soc_maxima, power, other_power]
    db.session.add_all(assets + sensors)
    db.session.flush()
    battery.flex_model = {
        "soc-min": "10 kWh",
        "soc-max": "90 kWh",
        "soc-maxima": {"sensor": soc_maxima.id},
    }
    db.session.commit()
    yield battery, foreign_battery, soc, soc_maxima, power, other_power
    for obj in sensors + assets:
        db.session.delete(obj)
    db.session.commit()


def groups_on_page(client, asset: GenericAsset) -> list[dict]:
    page = client.get(url_for("AssetCrudUI:graphs", id=asset.id), follow_redirects=True)
    assert page.status_code == 200
    (groups,) = re.findall(
        r"fastChartGroupSpec = (\[.*\]);", page.get_data(as_text=True)
    )
    return json.loads(groups)


def groups_after_save(client, asset: GenericAsset) -> list[dict]:
    response = client.get(f"/api/ui/asset/{asset.id}/chart_groups")
    assert response.status_code == 200, response.data
    return response.json


def test_chart_groups_cover_plots_of_flex_config_fields(
    client, db, battery_with_flex_config, as_prosumer_user1
):
    """Fixed values from a flex-config stay in the subplot they were added to, also after a save.

    What the server skips (here, a field that is not set, and another organisation's asset) takes no negative ID.
    """
    battery, foreign_battery, soc, soc_maxima, power, other_power = (
        battery_with_flex_config
    )
    battery.sensors_to_show = [
        {
            "title": "State of charge",
            "plots": [
                {"sensor": soc.id},
                {"asset": battery.id, "flex-model": "soc-min"},
                {"asset": battery.id, "flex-model": "soc-minima"},
                {"asset": foreign_battery.id, "flex-model": "soc-max"},
                {"asset": battery.id, "flex-model": "soc-max"},
                {"asset": battery.id, "flex-model": "soc-maxima"},
            ],
            "y-axis": "data",
        },
        {
            "title": "Capacity",
            "plots": [
                {"asset": battery.id, "flex-context": "site-consumption-capacity"}
            ],
        },
        {"title": None, "plots": [{"sensors": [power.id, other_power.id]}]},
        {
            "title": "Lower limit",
            "plots": [
                {"sensor": soc.id},
                {"asset": battery.id, "flex-model": "soc-min"},
            ],
        },
    ]
    db.session.commit()

    groups = groups_after_save(client, battery)

    assert [group["title"] for group in groups] == [
        "State of charge",
        "Capacity",
        "",
        "Lower limit",
    ]
    assert [sorted(group["sensor-ids"]) for group in groups] == [
        [-2, -1, *sorted([soc.id, soc_maxima.id])],
        [-3],
        sorted([power.id, other_power.id]),
        [-4, soc.id],
    ]
    assert [group["y-axis"] for group in groups] == ["data", None, None, None]
    # Sensors of different types go by what their shared unit measures, a single sensor by its own type,
    # and a fixed value by its name if there is no sensor.
    assert [group["sensor-type"] for group in groups] == [
        "energy",
        f"site-consumption-capacity ({battery.name})",
        "power",
        "state of charge",
    ]

    assert groups_on_page(client, battery) == groups

    # The chart data is loaded for just these sensors, under the same IDs.
    assert {sensor.id for sensor in battery.chart_sensors("default")} == {
        sensor_id for group in groups for sensor_id in group["sensor-ids"]
    }


def test_chart_groups_follow_an_edit_of_the_graphs(
    client, db, battery_with_flex_config, as_prosumer_user1
):
    """An empty list of graphs gives no subplots, while an asset whose graphs were never set gets suggested ones."""
    battery, _, soc, soc_maxima, *_ = battery_with_flex_config
    (suggested,) = groups_after_save(client, battery)
    assert len(suggested["sensor-ids"]) == 2

    battery.sensors_to_show = []
    db.session.commit()

    assert groups_after_save(client, battery) == []


def test_chart_groups_of_another_organisation_are_refused(
    client, battery_with_flex_config, as_prosumer_user1
):
    _, foreign_battery, *_ = battery_with_flex_config
    response = client.get(f"/api/ui/asset/{foreign_battery.id}/chart_groups")
    assert response.status_code == 403


def test_chart_groups_are_not_served_under_the_former_prefix(
    client, battery_with_flex_config, as_prosumer_user1
):
    battery, *_ = battery_with_flex_config
    assert client.get(f"/api/dev/asset/{battery.id}").status_code == 200
    assert client.get(f"/api/dev/asset/{battery.id}/chart_groups").status_code == 404
