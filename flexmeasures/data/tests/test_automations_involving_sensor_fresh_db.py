"""A price sensor that a report automation's config refers to: found as involved, and what is left once it is deleted."""

from datetime import timedelta

import pytest
from marshmallow import ValidationError

from flexmeasures.data.models.automations import Automation
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.schemas.reporting.profit import ProfitOrLossReporterConfigSchema
from flexmeasures.data.services.automations import get_automations_involving_sensor
from flexmeasures.data.services.sensors import delete_sensor


@pytest.mark.parametrize(
    "source_filter",
    [{}, {"source-types": ["forecaster"]}],
    ids=["a sensor only", "with a source filter"],
)
def test_deleting_the_price_sensor_of_a_report_automation(app, fresh_db, source_filter):
    """The automation is found as involving its price sensor, and once that sensor is deleted, its stored config is refused for the missing sensor.

    Nothing keeps the sensor from being deleted, and the config keeps referring to it:
    a reporter config is stored as JSON on its data source, without a foreign key.
    """
    asset = GenericAsset(
        name="Priced site",
        generic_asset_type=GenericAssetType(name="Priced asset type"),
    )
    price, power, costs = (
        Sensor(name, generic_asset=asset, event_resolution=resolution, unit=unit)
        for name, resolution, unit in [
            ("price", timedelta(hours=1), "EUR/MWh"),
            ("power", timedelta(hours=1), "MW"),
            ("costs", timedelta(days=1), "EUR"),
        ]
    )
    fresh_db.session.add_all([price, power, costs])
    fresh_db.session.flush()
    price_id = price.id
    generator = DataSource(
        "Seita",
        type="reporter",
        model="ProfitOrLossReporter",
        attributes={
            "data_generator": {
                "config": {
                    "consumption-price": {"sensor": price_id, **source_filter},
                    "loss-is-positive": True,
                }
            }
        },
    )
    automation = Automation(
        asset=asset,
        generator=generator,
        type="reporting",
        name="Daily costs",
        cronstr="0 1 * * *",
        timezone="UTC",
        active=True,
        parameters={
            "input": [{"sensor": power.id}],
            "output": [{"sensor": costs.id}],
            "start-offset": "-1D,DB",
            "end-offset": "DB",
        },
    )
    fresh_db.session.add_all([generator, automation])
    fresh_db.session.commit()

    assert get_automations_involving_sensor(price) == [automation]

    delete_sensor(price)
    fresh_db.session.commit()
    fresh_db.session.expire_all()

    assert fresh_db.session.get(Sensor, price_id) is None
    stored_config = generator.attributes["data_generator"]["config"]
    assert stored_config["consumption-price"]["sensor"] == price_id
    with pytest.raises(ValidationError) as e:
        ProfitOrLossReporterConfigSchema().load(stored_config)
    assert e.value.messages == {
        "consumption-price": {"sensor": [f"No sensor found with ID {price_id}."]}
    }
