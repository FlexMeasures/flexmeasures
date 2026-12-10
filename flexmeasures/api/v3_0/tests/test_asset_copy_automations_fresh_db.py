"""Copying an asset subtree also copies its automations (see issue #2528)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from flask import url_for
from sqlalchemy import func, select

from flexmeasures import Forecaster
from flexmeasures.api.common.utils.api_utils import copy_asset
from flexmeasures.data.models.automations import Automation
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.services.automation_copies import OUTPUT_SCOPED_AUTOMATION_TYPES
from flexmeasures.data.services.data_sources import get_data_generator

OLD_CURSOR = datetime(2020, 1, 1, 6, 0, tzinfo=timezone.utc)


def _add_sensor(db, asset: GenericAsset, name: str) -> Sensor:
    """Add a 15-minute power sensor to an asset."""
    sensor = Sensor(
        name=name,
        generic_asset=asset,
        event_resolution=timedelta(minutes=15),
        unit="MW",
    )
    db.session.add(sensor)
    db.session.flush()
    return sensor


def _add_automation(
    db,
    asset: GenericAsset,
    name: str,
    parameters: dict,
    config: dict | None = None,
    generator: DataSource | None = None,
) -> Automation:
    """Add an active forecast automation with a past cursor, so that a copy's fresh cursor stands out."""
    if generator is None:
        forecaster = get_data_generator(
            source=None,
            model="TrainPredictPipeline",
            config=config or {},
            save_config=True,
            data_generator_type=Forecaster,
        )
        assert forecaster is not None
        generator = forecaster.data_source
    db.session.flush()
    automation = Automation(
        asset=asset,
        generator=generator,
        type="forecasting",
        name=name,
        cronstr="0 6 * * *",
        timezone="Europe/Amsterdam",
        active=True,
        cursor=OLD_CURSOR,
        parameters=parameters,
    )
    db.session.add(automation)
    db.session.flush()
    return automation


@pytest.fixture()
def automated_site(fresh_db, setup_generic_assets_fresh_db):
    """A two-level asset subtree whose automations reference sensors across it.

    Layout:

    Site (Prosumer)
    ├── power sensor, forecast by the site automation with the meter's temperature as a regressor
    └── Meter (child)
          └── temperature sensor, forecast by the meter automation

    A second Prosumer asset sits outside the subtree, to reference from tests about external sensors.
    """
    site = setup_generic_assets_fresh_db["test_battery"]
    meter = GenericAsset(
        name="Test meter",
        generic_asset_type=site.generic_asset_type,
        owner=site.owner,
        parent_asset=site,
    )
    neighbour = GenericAsset(
        name="Test neighbouring site",
        generic_asset_type=site.generic_asset_type,
        owner=site.owner,
    )
    fresh_db.session.add_all([meter, neighbour])
    fresh_db.session.flush()

    power = _add_sensor(fresh_db, site, "site power")
    temperature = _add_sensor(fresh_db, meter, "meter temperature")
    neighbouring_power = _add_sensor(fresh_db, neighbour, "neighbouring power")

    site_automation = _add_automation(
        fresh_db,
        asset=site,
        name="Site power forecasts",
        parameters={"sensor": power.id, "sensor-to-save": power.id},
        config={"regressors": [temperature.id]},
    )
    meter_automation = _add_automation(
        fresh_db,
        asset=meter,
        name="Meter temperature forecasts",
        parameters={"sensor": temperature.id},
    )
    fresh_db.session.commit()
    return dict(
        site=site,
        meter=meter,
        neighbour=neighbour,
        power=power,
        temperature=temperature,
        neighbouring_power=neighbouring_power,
        site_automation=site_automation,
        meter_automation=meter_automation,
    )


def _automations_of(db, asset: GenericAsset) -> list[Automation]:
    """The automations of one asset, oldest first."""
    return (
        db.session.scalars(
            select(Automation)
            .filter(Automation.asset_id == asset.id)
            .order_by(Automation.id)
        )
        .unique()
        .all()
    )


def _child_of(db, asset: GenericAsset) -> GenericAsset:
    """The single child asset of an asset."""
    return db.session.scalars(
        select(GenericAsset).filter(GenericAsset.parent_asset_id == asset.id)
    ).one()


def _sensor_named(db, asset: GenericAsset, name: str) -> Sensor:
    """The sensor of an asset with the given name."""
    return db.session.scalars(
        select(Sensor).filter(Sensor.generic_asset_id == asset.id, Sensor.name == name)
    ).one()


def test_the_output_scoped_automation_types_are_supported():
    """The copy checks output scope by type name, so a renamed type would quietly stop being checked."""
    assert OUTPUT_SCOPED_AUTOMATION_TYPES <= set(Automation.SUPPORTED_TYPES), (
        f"{sorted(OUTPUT_SCOPED_AUTOMATION_TYPES - set(Automation.SUPPORTED_TYPES))} is not a supported automation type any more"
        f" (supported: {Automation.SUPPORTED_TYPES}), so its output scope is never checked"
    )


def test_copy_copies_direct_and_descendant_automations(fresh_db, automated_site):
    """Automations on the copied asset and on its descendants are copied, inactive and without run history."""
    # One original opted out of monitoring, so that the copies show they keep that choice rather than the default.
    automated_site["meter_automation"].monitored = False
    asset_copy = copy_asset(automated_site["site"])

    assert asset_copy.skipped_automations == []
    site_copy = asset_copy.asset
    meter_copy = _child_of(fresh_db, site_copy)

    copied_site_automations = _automations_of(fresh_db, site_copy)
    copied_meter_automations = _automations_of(fresh_db, meter_copy)
    assert [automation.name for automation in copied_site_automations] == [
        "Site power forecasts"
    ]
    assert [automation.name for automation in copied_meter_automations] == [
        "Meter temperature forecasts"
    ]

    for copied, original in (
        (copied_site_automations[0], automated_site["site_automation"]),
        (copied_meter_automations[0], automated_site["meter_automation"]),
    ):
        assert copied.id != original.id
        assert copied.type == original.type
        assert copied.cronstr == original.cronstr
        assert copied.timezone == original.timezone
        assert copied.monitored == original.monitored
        # A copy waits to be switched on, and starts without the original's run history.
        assert copied.active is False
        assert copied.cursor > OLD_CURSOR

        # The original is left untouched.
        assert original.active is True
        assert original.cursor == OLD_CURSOR


def test_copied_automations_point_at_the_copied_sensors(fresh_db, automated_site):
    """Sensor references in parameters and in generator configuration follow the copy, across assets."""
    original_generator = automated_site["site_automation"].generator
    original_config = dict(original_generator.attributes["data_generator"]["config"])

    asset_copy = copy_asset(automated_site["site"])
    site_copy = asset_copy.asset
    meter_copy = _child_of(fresh_db, site_copy)
    power_copy = _sensor_named(fresh_db, site_copy, "site power")
    temperature_copy = _sensor_named(fresh_db, meter_copy, "meter temperature")

    copied_site_automation = _automations_of(fresh_db, site_copy)[0]
    copied_meter_automation = _automations_of(fresh_db, meter_copy)[0]

    # Parameters point at the copied sensors, not at the originals.
    assert copied_site_automation.parameters["sensor"] == power_copy.id
    assert copied_site_automation.parameters["sensor-to-save"] == power_copy.id
    assert copied_meter_automation.parameters["sensor"] == temperature_copy.id

    # The regressor on the other asset in the subtree follows the copy too.
    copied_config = copied_site_automation.generator.attributes["data_generator"][
        "config"
    ]
    assert copied_config["future-regressors"] == [temperature_copy.id]
    assert copied_config["past-regressors"] == [temperature_copy.id]

    # The copy got its own generator, so editing it cannot change the original's.
    assert (
        copied_site_automation.generator_id
        != automated_site["site_automation"].generator_id
    )
    assert original_generator.attributes["data_generator"]["config"] == original_config
    assert automated_site["site_automation"].parameters["sensor"] == (
        automated_site["power"].id
    )


def test_copied_automation_keeps_a_public_regressor(
    fresh_db, setup_generic_assets_fresh_db, automated_site
):
    """A regressor on a public asset stays shared, as every organisation may read it."""
    public_sensor = _add_sensor(
        fresh_db, setup_generic_assets_fresh_db["troposphere"], "public irradiance"
    )
    automation = _add_automation(
        fresh_db,
        asset=automated_site["meter"],
        name="Meter forecasts with public regressor",
        parameters={"sensor": automated_site["temperature"].id},
        config={"regressors": [public_sensor.id]},
    )
    fresh_db.session.commit()

    asset_copy = copy_asset(automated_site["site"])

    assert asset_copy.skipped_automations == []
    meter_copy = _child_of(fresh_db, asset_copy.asset)
    copied = [
        copied_automation
        for copied_automation in _automations_of(fresh_db, meter_copy)
        if copied_automation.name == automation.name
    ][0]
    copied_config = copied.generator.attributes["data_generator"]["config"]
    assert copied_config["future-regressors"] == [public_sensor.id]
    # An unchanged configuration is shared, rather than duplicated.
    assert copied.generator_id == automation.generator_id


@pytest.mark.parametrize("entry", ["auto", {"sensor": "auto", "lower": "0 kW"}])
def test_copied_automation_keeps_an_entry_naming_the_sensor_it_forecasts(
    fresh_db, automated_site, entry
):
    """An entry written as "auto" copies as it stands, naming no sensor to be pointed at a copy.

    It is the one entry that is never tied to a sensor, so it needs neither remapping nor a readability check:
    whichever sensor the copy forecasts is the sensor it describes.
    Bare and qualified are copied separately, since one config may describe that sensor only once.
    """
    automation = _add_automation(
        fresh_db,
        asset=automated_site["meter"],
        name="Meter forecasts qualifying their own target",
        parameters={"sensor": automated_site["temperature"].id},
        config={"past-regressors": [entry]},
    )
    fresh_db.session.commit()

    asset_copy = copy_asset(automated_site["site"])

    assert asset_copy.skipped_automations == []
    meter_copy = _child_of(fresh_db, asset_copy.asset)
    copied = [
        copied_automation
        for copied_automation in _automations_of(fresh_db, meter_copy)
        if copied_automation.name == automation.name
    ][0]
    copied_config = copied.generator.attributes["data_generator"]["config"]
    assert copied_config["past-regressors"] == [entry]
    # Nothing was remapped, so the copy shares the configuration rather than duplicating it.
    assert copied.generator_id == automation.generator_id


def test_cross_organisation_copy_checks_the_sources_an_auto_entry_filters_on(
    fresh_db, setup_accounts_fresh_db, automated_site
):
    """An entry written as "auto" names no sensor, but its source filters still name data sources.

    A copy into another organisation has to check those as it would on any sensor reference,
    or an automation reading one organisation's private source would carry it into another.
    """
    site = automated_site["site"]
    private_source = DataSource(
        name="private meter", type="script", account_id=site.account_id
    )
    fresh_db.session.add(private_source)
    fresh_db.session.flush()
    automation = _add_automation(
        fresh_db,
        asset=automated_site["meter"],
        name="Meter forecasts trained on a private source",
        parameters={"sensor": automated_site["temperature"].id},
        config={
            "past-regressors": [{"sensor": "auto", "sources": [private_source.id]}]
        },
    )
    fresh_db.session.commit()

    asset_copy = copy_asset(site, account=setup_accounts_fresh_db["Supplier"])

    skipped = [
        skipped_automation
        for skipped_automation in asset_copy.skipped_automations
        if skipped_automation.automation_id == automation.id
    ]
    assert len(skipped) == 1
    assert f"data source {private_source.id}" in skipped[0].reason


def test_copy_within_the_same_organisation_keeps_an_external_regressor(
    fresh_db, automated_site
):
    """A regressor elsewhere in the same organisation stays usable, because the copy may still read it."""
    elsewhere = automated_site["neighbouring_power"]
    automation = _add_automation(
        fresh_db,
        asset=automated_site["site"],
        name="Site forecasts with neighbouring regressor",
        parameters={"sensor": automated_site["power"].id},
        config={"regressors": [elsewhere.id]},
    )
    fresh_db.session.commit()

    asset_copy = copy_asset(automated_site["site"])

    assert asset_copy.skipped_automations == []
    copied = [
        copied_automation
        for copied_automation in _automations_of(fresh_db, asset_copy.asset)
        if copied_automation.name == automation.name
    ][0]
    copied_config = copied.generator.attributes["data_generator"]["config"]
    assert copied_config["future-regressors"] == [elsewhere.id]


def test_cross_organisation_copy_skips_an_automation_reading_private_data(
    fresh_db, setup_accounts_fresh_db, automated_site
):
    """Copying to another organisation drops the automations that would read the first organisation's private data."""
    private_sensor = automated_site["neighbouring_power"]
    unsafe_automation = _add_automation(
        fresh_db,
        asset=automated_site["meter"],
        name="Meter forecasts with private regressor",
        parameters={"sensor": automated_site["temperature"].id},
        config={"regressors": [private_sensor.id]},
    )
    fresh_db.session.commit()
    data_sources_before = fresh_db.session.scalar(
        select(func.count()).select_from(DataSource)
    )

    asset_copy = copy_asset(
        automated_site["site"], account=setup_accounts_fresh_db["Supplier"]
    )

    # The asset, its sensors and the automations that are safe to copy all made it.
    site_copy = asset_copy.asset
    assert site_copy.account_id == setup_accounts_fresh_db["Supplier"].id
    meter_copy = _child_of(fresh_db, site_copy)
    assert _sensor_named(fresh_db, meter_copy, "meter temperature") is not None
    assert [automation.name for automation in _automations_of(fresh_db, site_copy)] == [
        "Site power forecasts"
    ]
    assert [
        automation.name for automation in _automations_of(fresh_db, meter_copy)
    ] == ["Meter temperature forecasts"]

    # The unsafe automation is reported, and left no records behind.
    assert len(asset_copy.skipped_automations) == 1
    skipped = asset_copy.skipped_automations[0]
    assert skipped.automation_id == unsafe_automation.id
    assert skipped.name == unsafe_automation.name
    assert skipped.asset_id == automated_site["meter"].id
    assert f"sensor {private_sensor.id}" in skipped.reason
    assert (
        fresh_db.session.scalar(
            select(func.count())
            .select_from(Automation)
            .filter(Automation.name == unsafe_automation.name)
        )
        == 1
    )
    # Only the copied site automation needed a generator of its own, so the skipped one left no data source behind.
    assert (
        fresh_db.session.scalar(select(func.count()).select_from(DataSource))
        == data_sources_before + 1
    )

    # The original automation is untouched.
    assert unsafe_automation.active is True
    assert unsafe_automation.parameters["sensor"] == automated_site["temperature"].id


def test_copy_skips_an_automation_whose_generator_is_unavailable(
    fresh_db, automated_site
):
    """An automation whose data generator this instance does not know is skipped, not guessed at."""
    unknown_generator = DataSource(
        name="plugin forecaster",
        type="forecaster",
        model="ForecasterFromAPluginThatIsNotInstalled",
    )
    fresh_db.session.add(unknown_generator)
    fresh_db.session.flush()
    automation = _add_automation(
        fresh_db,
        asset=automated_site["site"],
        name="Forecasts from an unavailable generator",
        parameters={"sensor": automated_site["power"].id},
        generator=unknown_generator,
    )
    fresh_db.session.commit()

    asset_copy = copy_asset(automated_site["site"])

    assert [skipped.automation_id for skipped in asset_copy.skipped_automations] == [
        automation.id
    ]
    assert "data generator" in asset_copy.skipped_automations[0].reason
    assert [copied.name for copied in _automations_of(fresh_db, asset_copy.asset)] == [
        "Site power forecasts"
    ]


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user_2@seita.nl"], indirect=True
)
def test_copy_asset_api_runs_copied_automations_as_the_copying_user(
    client,
    fresh_db,
    setup_roles_users_fresh_db,
    automated_site,
    requesting_user,
):
    """Automations copied through the API run as the user who copied them,
    so that user's access is checked again before each run."""
    from werkzeug.exceptions import Forbidden

    from flexmeasures.data.services.automations import run_automation

    response = client.post(
        url_for("AssetAPI:copy_assets", id=automated_site["site"].id)
    )
    assert response.status_code == 201, response.json

    copied_automations = _automations_of(
        fresh_db, fresh_db.session.get(GenericAsset, response.json["asset"])
    )
    assert copied_automations
    for copied_automation in copied_automations:
        assert copied_automation.execution_user_id == requesting_user.id

    # Once the copying user is deactivated, the copy no longer runs
    requesting_user.active = False
    fresh_db.session.commit()
    with pytest.raises(Forbidden):
        run_automation(copied_automations[0])


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user_2@seita.nl"], indirect=True
)
def test_copy_asset_api_reports_skipped_automations(
    client,
    fresh_db,
    setup_roles_users_fresh_db,
    setup_generic_assets_fresh_db,
    automated_site,
    requesting_user,
):
    """The copy endpoint says which automations it left out, and why."""
    private_sensor = _add_sensor(
        fresh_db, setup_generic_assets_fresh_db["test_wind_turbine"], "supplier sensor"
    )
    unsafe_automation = _add_automation(
        fresh_db,
        asset=automated_site["site"],
        name="Site forecasts with supplier regressor",
        parameters={"sensor": automated_site["power"].id},
        config={"regressors": [private_sensor.id]},
    )
    fresh_db.session.commit()

    response = client.post(
        url_for("AssetAPI:copy_assets", id=automated_site["site"].id)
    )

    assert response.status_code == 201
    assert response.json["skipped-automations"] == [
        {
            "id": unsafe_automation.id,
            "name": unsafe_automation.name,
            "asset": automated_site["site"].id,
            "reason": (
                f"It references sensor {private_sensor.id}, which lies outside the copied assets"
                " and which the destination organisation cannot read."
            ),
        }
    ]
    assert "1 automation(s) could not be copied." in response.json["message"]

    copied_names = [
        automation.name
        for automation in _automations_of(
            fresh_db, fresh_db.session.get(GenericAsset, response.json["asset"])
        )
    ]
    assert copied_names == ["Site power forecasts"]


def test_copy_skips_an_automation_whose_parameters_are_malformed(
    fresh_db, automated_site
):
    """Parameters reach the remapper unvalidated, so a malformed one must skip that automation alone."""
    malformed = _add_automation(
        fresh_db,
        asset=automated_site["site"],
        name="Malformed parameters",
        # A list where a sensor ID belongs, as a hand-edited or legacy row may hold.
        parameters={"sensor": [automated_site["power"].id]},
    )
    fresh_db.session.commit()

    asset_copy = copy_asset(automated_site["site"])

    assert [skipped.name for skipped in asset_copy.skipped_automations] == [
        malformed.name
    ]
    assert "sensor ID" in asset_copy.skipped_automations[0].reason
    # The rest of the copy went through.
    assert [
        automation.name for automation in _automations_of(fresh_db, asset_copy.asset)
    ] == ["Site power forecasts"]


def test_copy_skips_an_automation_whose_stored_config_no_longer_validates(
    fresh_db, automated_site
):
    """A stored generator config that no longer loads must skip that automation alone."""
    generator = DataSource(
        name="legacy forecaster",
        type="forecaster",
        model="TrainPredictPipeline",
        # A scalar where a list of regressors belongs.
        attributes={"data_generator": {"config": {"future-regressors": 12345}}},
    )
    fresh_db.session.add(generator)
    fresh_db.session.flush()
    malformed = _add_automation(
        fresh_db,
        asset=automated_site["site"],
        name="Malformed config",
        parameters={"sensor": automated_site["power"].id},
        generator=generator,
    )
    fresh_db.session.commit()

    asset_copy = copy_asset(automated_site["site"])

    assert [skipped.name for skipped in asset_copy.skipped_automations] == [
        malformed.name
    ]
    assert "no longer validates" in asset_copy.skipped_automations[0].reason
    assert [
        automation.name for automation in _automations_of(fresh_db, asset_copy.asset)
    ] == ["Site power forecasts"]


def test_an_automation_that_times_its_runs_is_copied(fresh_db, automated_site):
    """An automation timing its runs with offsets is copied, rather than refused for the timing every automation uses.

    A run resolves those offsets into the window it computes,
    so the parameters an automation stores hold the offsets and not the window, which is what its data generator's schema describes.
    """
    automation = _add_automation(
        fresh_db,
        asset=automated_site["site"],
        name="Day-ahead forecasts",
        parameters={
            "sensor": automated_site["power"].id,
            "start-offset": "1D,DB",
            "duration": "P1D",
        },
    )
    fresh_db.session.commit()

    asset_copy = copy_asset(automated_site["site"])

    assert asset_copy.skipped_automations == []
    copied = [
        copied_automation
        for copied_automation in _automations_of(fresh_db, asset_copy.asset)
        if copied_automation.name == automation.name
    ][0]
    copied_power = _sensor_named(fresh_db, asset_copy.asset, "site power")
    assert copied.parameters == {
        "sensor": copied_power.id,
        "start-offset": "1D,DB",
        "duration": "P1D",
    }


def test_a_report_automation_is_copied(fresh_db, automated_site):
    """A report automation is copied, although the window its reporter requires is one each run resolves."""
    from flexmeasures.data.models.reporting import Reporter
    from flexmeasures.data.services.data_sources import get_data_generator

    reporter = get_data_generator(
        source=None,
        model="PandasReporter",
        config={
            "required_input": [{"name": "power"}],
            "required_output": [{"name": "power"}],
            "transformations": [],
        },
        save_config=True,
        data_generator_type=Reporter,
    )
    assert reporter is not None
    automation = Automation(
        asset=automated_site["site"],
        generator=reporter.data_source,
        type="reporting",
        name="Daily report",
        cronstr="0 1 * * *",
        timezone="UTC",
        active=True,
        cursor=OLD_CURSOR,
        parameters={
            "input": [{"name": "power", "sensor": automated_site["temperature"].id}],
            "output": [{"name": "power", "sensor": automated_site["power"].id}],
            "start-offset": "-1D,DB",
            "end-offset": "DB",
        },
    )
    fresh_db.session.add(automation)
    fresh_db.session.commit()

    asset_copy = copy_asset(automated_site["site"])

    assert asset_copy.skipped_automations == []
    copied = [
        copied_automation
        for copied_automation in _automations_of(fresh_db, asset_copy.asset)
        if copied_automation.name == automation.name
    ][0]
    meter_copy = _child_of(fresh_db, asset_copy.asset)
    copied_temperature = _sensor_named(fresh_db, meter_copy, "meter temperature")
    copied_power = _sensor_named(fresh_db, asset_copy.asset, "site power")
    # Its inputs and outputs point at the copied sensors, and its timing is kept as it is.
    assert copied.parameters["input"] == [
        {"name": "power", "sensor": copied_temperature.id}
    ]
    assert copied.parameters["output"] == [{"name": "power", "sensor": copied_power.id}]
    assert copied.parameters["start-offset"] == "-1D,DB"


@pytest.mark.parametrize(
    "stored_price",
    [
        lambda sensor_id: {"consumption-price": {"sensor": sensor_id}},
        lambda sensor_id: {"consumption-price-sensor": sensor_id},
        lambda sensor_id: {"consumption_price_sensor": sensor_id},
    ],
    ids=["reference", "older spelling", "oldest spelling"],
)
def test_a_copied_report_automation_points_its_price_reference_at_the_copied_sensor(
    fresh_db, automated_site, stored_price
):
    """The price a ProfitOrLossReporter reads is remapped inside its sensor reference, and under the spellings a stored config may still have."""
    site = automated_site["site"]
    price, costs = (
        Sensor(name, generic_asset=site, event_resolution=resolution, unit=unit)
        for name, resolution, unit in [
            ("site price", timedelta(minutes=15), "EUR/MWh"),
            ("site costs", timedelta(days=1), "EUR"),
        ]
    )
    fresh_db.session.add_all([price, costs])
    fresh_db.session.flush()
    generator = DataSource(
        "Seita",
        type="reporter",
        model="ProfitOrLossReporter",
        attributes={
            "data_generator": {
                "config": {**stored_price(price.id), "loss-is-positive": True}
            }
        },
    )
    fresh_db.session.add(generator)
    automation = Automation(
        asset=site,
        generator=generator,
        type="reporting",
        name="Daily costs",
        cronstr="0 1 * * *",
        timezone="UTC",
        active=True,
        cursor=OLD_CURSOR,
        parameters={
            "input": [{"sensor": automated_site["power"].id}],
            "output": [{"sensor": costs.id}],
            "start-offset": "-1D,DB",
            "end-offset": "DB",
        },
    )
    fresh_db.session.add(automation)
    fresh_db.session.commit()

    asset_copy = copy_asset(site)

    assert asset_copy.skipped_automations == []
    copied = [
        copied_automation
        for copied_automation in _automations_of(fresh_db, asset_copy.asset)
        if copied_automation.name == automation.name
    ][0]
    copied_price = _sensor_named(fresh_db, asset_copy.asset, "site price")
    assert copied.generator.id != generator.id
    assert copied.generator.attributes["data_generator"]["config"] == {
        **stored_price(copied_price.id),
        "loss-is-positive": True,
    }


@pytest.mark.parametrize(
    "key, reference",
    [
        ("user-source-ids", "data source"),
        ("user_source_ids", "data source"),
        ("source-account", "organisation"),
        ("source_account_ids", "organisation"),
    ],
)
def test_cross_organisation_copy_checks_the_sources_a_report_input_filters_on(
    fresh_db, setup_accounts_fresh_db, automated_site, key, reference
):
    """A report's input names data sources and organisations to filter on, in either spelling its schema accepts.

    A copy into another organisation has to check both spellings,
    or a report reading one organisation's private source would carry it into another.
    """
    from flexmeasures.data.models.reporting import Reporter

    site = automated_site["site"]
    private_source = DataSource(
        name="private meter", type="script", account_id=site.account_id
    )
    fresh_db.session.add(private_source)
    fresh_db.session.flush()
    reporter = get_data_generator(
        source=None,
        model="PandasReporter",
        config={
            "required_input": [{"name": "power"}],
            "required_output": [{"name": "power"}],
            "transformations": [],
        },
        save_config=True,
        data_generator_type=Reporter,
    )
    assert reporter is not None
    referenced_id = private_source.id if reference == "data source" else site.account_id
    automation = Automation(
        asset=site,
        generator=reporter.data_source,
        type="reporting",
        name="Report on a private source",
        cronstr="0 1 * * *",
        timezone="UTC",
        active=True,
        cursor=OLD_CURSOR,
        parameters={
            "input": [
                {
                    "name": "power",
                    "sensor": automated_site["temperature"].id,
                    key: [referenced_id],
                }
            ],
            "output": [{"name": "power", "sensor": automated_site["power"].id}],
            "start-offset": "-1D,DB",
            "end-offset": "DB",
        },
    )
    fresh_db.session.add(automation)
    fresh_db.session.commit()

    asset_copy = copy_asset(site, account=setup_accounts_fresh_db["Supplier"])

    skipped = [
        skipped_automation
        for skipped_automation in asset_copy.skipped_automations
        if skipped_automation.automation_id == automation.id
    ]
    assert len(skipped) == 1
    assert f"{reference} {referenced_id}" in skipped[0].reason


def test_a_schedule_automation_is_skipped_with_a_reason_of_its_own(
    fresh_db, automated_site
):
    """A schedule automation is not copied yet, and says why, rather than reporting what its scheduler does not describe."""
    from flexmeasures.data.models.data_sources import DataSource

    scheduler_source = DataSource(
        name="FlexMeasures",
        type="scheduler",
        model="StorageScheduler",
        version="1",
    )
    fresh_db.session.add(scheduler_source)
    fresh_db.session.flush()
    fresh_db.session.add(
        Automation(
            asset=automated_site["site"],
            generator=scheduler_source,
            type="scheduling",
            name="Nightly schedules",
            cronstr="0 0 * * *",
            timezone="UTC",
            active=True,
            cursor=OLD_CURSOR,
            parameters={"flex-model": [{"sensor": automated_site["power"].id}]},
        )
    )
    fresh_db.session.commit()

    asset_copy = copy_asset(automated_site["site"])

    skipped = [
        skipped_automation
        for skipped_automation in asset_copy.skipped_automations
        if skipped_automation.name == "Nightly schedules"
    ]
    assert len(skipped) == 1
    assert "cannot be copied yet" in skipped[0].reason
    assert "flex config" in skipped[0].reason


def test_a_copy_records_under_a_data_source_of_its_own_organisation(
    fresh_db, setup_accounts_fresh_db, automated_site
):
    """A copy that lands in another organisation records under a data source of that organisation.

    A data source of the organisation the automation came from would attribute the copy's results to that organisation,
    where a source filter on the copy's own organisation would not find them.
    """
    supplier = setup_accounts_fresh_db["Supplier"]

    asset_copy = copy_asset(automated_site["site"], account=supplier)

    assert asset_copy.skipped_automations == []
    copied = _automations_of(fresh_db, asset_copy.asset)[0]
    # Its configuration names the copied sensors, so the copy has a data source of its own.
    assert copied.generator_id != automated_site["site_automation"].generator_id
    assert copied.generator.account_id == supplier.id


@pytest.mark.parametrize(
    "requesting_user",
    ["test_consultancy_user_without_consultant_access@seita.nl"],
    indirect=True,
)
def test_a_copy_keeps_no_reference_its_maker_cannot_read(
    fresh_db,
    setup_roles_users_fresh_db,
    setup_accounts_fresh_db,
    automated_site,
    requesting_user,
):
    """A reference kept as it is has to be one the user doing the copying may read, not only their organisation.

    A consultancy reads its client's data, but only through its users who hold the consultant role,
    so a copy made by one of its other users cannot keep pointing at that client's sensor.
    """
    asset_type = automated_site["site"].generic_asset_type
    consultancy_site = GenericAsset(
        name="Consultancy site",
        generic_asset_type=asset_type,
        owner=setup_accounts_fresh_db["Consultancy"],
    )
    client_asset = GenericAsset(
        name="Client site",
        generic_asset_type=asset_type,
        owner=setup_accounts_fresh_db["ConsultancyClient"],
    )
    fresh_db.session.add_all([consultancy_site, client_asset])
    consultancy_power = _add_sensor(fresh_db, consultancy_site, "consultancy power")
    client_power = _add_sensor(fresh_db, client_asset, "client power")
    automation = _add_automation(
        fresh_db,
        asset=consultancy_site,
        name="Forecasts reading the client's sensor",
        parameters={"sensor": consultancy_power.id},
        config={"regressors": [client_power.id]},
    )
    fresh_db.session.commit()

    asset_copy = copy_asset(consultancy_site)

    skipped = [
        skipped_automation
        for skipped_automation in asset_copy.skipped_automations
        if skipped_automation.automation_id == automation.id
    ]
    assert len(skipped) == 1
    assert str(client_power.id) in skipped[0].reason


def test_a_copy_waits_for_the_copies_of_what_its_original_waits_for(
    fresh_db, automated_site
):
    """Within the copied subtree, a dependency points at the copied automation; outside it, at the very automation the original waits for."""
    from flexmeasures.data.models.automations import AutomationDependency

    neighbouring_automation = _add_automation(
        fresh_db,
        asset=automated_site["neighbour"],
        name="Neighbouring power forecasts",
        parameters={"sensor": automated_site["neighbouring_power"].id},
    )
    site_automation = automated_site["site_automation"]
    fresh_db.session.add_all(
        [
            AutomationDependency(
                automation=site_automation,
                upstream=automated_site["meter_automation"],
            ),
            AutomationDependency(
                automation=site_automation,
                upstream=neighbouring_automation,
                allow_failure=True,
            ),
        ]
    )
    fresh_db.session.commit()

    site_copy = copy_asset(automated_site["site"]).asset

    copied_site_automation = _automations_of(fresh_db, site_copy)[0]
    copied_meter_automation = _automations_of(fresh_db, _child_of(fresh_db, site_copy))[
        0
    ]
    assert sorted(
        (dependency.upstream_id, dependency.allow_failure)
        for dependency in copied_site_automation.dependencies
    ) == sorted(
        [
            (copied_meter_automation.id, False),
            (neighbouring_automation.id, True),
        ]
    )
    # The original keeps waiting for what it waited for.
    assert {dependency.upstream_id for dependency in site_automation.dependencies} == {
        automated_site["meter_automation"].id,
        neighbouring_automation.id,
    }
