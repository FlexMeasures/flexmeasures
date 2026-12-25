"""Verify that a price sensor's last known price still affects the rest of the schedule."""

from datetime import datetime, timedelta, timezone

import numpy as np

from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.planning.storage import StorageScheduler
from flexmeasures.data.models.time_series import Sensor, TimedBelief

RUN_UNDER_EACH_SOLVER = True


def test_storage_scheduler_carries_last_sensor_price_forward(fresh_db):
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    resolution = timedelta(hours=1)
    end = start + 3 * resolution
    asset = GenericAsset(
        name="Price coverage battery",
        generic_asset_type=GenericAssetType(name="battery"),
    )
    power = Sensor(
        name="Battery power",
        unit="MW",
        generic_asset=asset,
        event_resolution=resolution,
    )
    price = Sensor(
        name="Consumption price",
        unit="EUR/MWh",
        generic_asset=asset,
        event_resolution=resolution,
    )
    source = DataSource(name="Price coverage test", type="demo")
    fresh_db.session.add_all([power, price, source])
    fresh_db.session.flush()
    fresh_db.session.add_all(
        [
            TimedBelief(
                sensor=price,
                source=source,
                event_start=start + offset * resolution,
                belief_horizon=timedelta(days=1),
                event_value=value,
            )
            for offset, value in enumerate([20, 100])
        ]
    )
    fresh_db.session.commit()

    scheduler = StorageScheduler(
        power,
        start,
        end,
        resolution,
        belief_time=start,
        flex_model={
            "soc-at-start": "0 MWh",
            "soc-max": "1 MWh",
            "soc-minima": [{"datetime": end.isoformat(), "value": "1 MWh"}],
            "power-capacity": "1 MW",
            "production-capacity": "0 MW",
            "prefer-charging-sooner": False,
        },
        flex_context={"consumption-price": {"sensor": price.id}},
        return_multiple=True,
    )

    schedule = scheduler.compute()[0]["data"]

    # Free energy in the last slot would make the scheduler postpone charging.
    np.testing.assert_allclose(schedule, [1, 0, 0], atol=1e-8)
