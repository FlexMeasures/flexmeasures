"""The subplot structure of an asset's chart, as the fast chart in the browser needs it."""

from __future__ import annotations

from typing import TYPE_CHECKING

from flexmeasures.data.models.charts.belief_charts import determine_shared_sensor_type

if TYPE_CHECKING:
    from flexmeasures.data.models.generic_assets import GenericAsset
    from flexmeasures.data.models.time_series import Sensor


def chart_groups(asset: GenericAsset) -> list[dict]:
    """List the subplots of the asset's chart, in order, mirroring those of the Vega-Lite chart.

    The graphs page uses this both when it loads and after its graphs were edited,
    because only the server knows which sensor IDs a plot of a flex-config field stands for:
    that of a referenced sensor, or a negative one made up for a fixed value.

    :param asset: The asset whose sensors_to_show make up the subplots.
    :returns:     One dict per subplot, in the form that groupData in fast-chart.js takes as its groupSpec.
    """
    groups = []
    for entry in asset.validate_sensors_to_show():
        sensors = [sensor for plot in entry["plots"] for sensor in plot["sensors"]]
        groups.append(
            {
                "title": entry["title"] or "",
                "sensor-ids": [sensor.id for sensor in sensors],
                "sensor-type": _y_axis_title(sensors),
                # Per-subplot y-axis mode: "data", [min, max], {min, max}, or None for the default (including zero).
                "y-axis": entry.get("y-axis"),
            }
        )
    return groups


def _y_axis_title(sensors: list[Sensor]) -> str:
    """Name what the sensors of one subplot measure, mirroring the y-axis titles of the Vega-Lite chart.

    This is the sensor type they share, or else the dimension of the unit they share (e.g. a group of kW sensors becomes "power").
    Fixed values (with a negative ID) only have a name, so they count only in a subplot without real sensors.
    """
    real_sensors = [sensor for sensor in sensors if sensor.id > 0]
    if not real_sensors:
        return sensors[0].name if sensors else ""
    for sensor in real_sensors:
        # Normally set by the chart methods, and read by determine_shared_sensor_type.
        sensor.sensor_type = sensor.get_attribute("sensor_type", sensor.name)
    return determine_shared_sensor_type(real_sensors)
