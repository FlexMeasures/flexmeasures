import pandas as pd
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from marshmallow import ValidationError

from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.time_series import Sensor, TimedBelief
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.schemas.sensors import SensorReference
from flexmeasures.data.models.planning.storage import StorageScheduler
from flexmeasures.data.models.planning.utils import get_series_from_quantity_or_sensor
from flexmeasures.utils.unit_utils import ur


def test_get_series_from_sensor_reference_source_filter_integration(fresh_db):
    """A :class:`SensorReference` with ``source_types`` returns only beliefs from matching sources.

    Two beliefs are stored for the same event: one from a "scheduler" source and one from a
    "forecaster" source. Querying via a :class:`SensorReference` with
    ``source_types=["scheduler"]`` returns only the scheduler value, while
    ``exclude_source_types=["scheduler"]`` returns only the forecaster value.
    """
    query_window = (
        pd.Timestamp("2025-06-01 08:00:00+02:00"),
        pd.Timestamp("2025-06-01 08:15:00+02:00"),
    )
    scheduler_source = DataSource(name="test-scheduler", type="scheduler")
    fresh_db.session.add(scheduler_source)
    forecaster_source = DataSource(name="test-forecaster", type="forecaster")
    fresh_db.session.add(forecaster_source)

    asset_type = GenericAssetType(name="test-asset-type-src-filter")
    fresh_db.session.add(asset_type)
    asset = GenericAsset(name="test-asset-src-filter", generic_asset_type=asset_type)
    fresh_db.session.add(asset)
    sensor = Sensor(
        name="test-sensor-src-filter",
        generic_asset=asset,
        event_resolution=timedelta(minutes=15),
        unit="kW",
    )
    fresh_db.session.add(sensor)
    fresh_db.session.flush()

    # Belief from scheduler source: value 100 kW
    scheduler_belief = TimedBelief(
        event_start=query_window[0],
        belief_horizon=timedelta(0),
        event_value=100.0,
        source=scheduler_source,
        sensor=sensor,
    )
    fresh_db.session.add(scheduler_belief)

    # Belief from forecaster source: value 200 kW
    forecaster_belief = TimedBelief(
        event_start=query_window[0],
        belief_horizon=timedelta(0),
        event_value=200.0,
        source=forecaster_source,
        sensor=sensor,
    )
    fresh_db.session.add(forecaster_belief)
    fresh_db.session.commit()

    # --- filter to scheduler only ---
    ref_scheduler = SensorReference(sensor=sensor, source_types=["scheduler"])
    result_scheduler = get_series_from_quantity_or_sensor(
        variable_quantity=ref_scheduler,
        query_window=query_window,
        resolution=sensor.event_resolution,
        unit="kW",
        as_instantaneous_events=False,
    )
    assert isinstance(result_scheduler, pd.Series)
    assert result_scheduler.iloc[0] == pytest.approx(100.0)

    # --- exclude scheduler (keep forecaster) ---
    ref_forecaster = SensorReference(sensor=sensor, exclude_source_types=["scheduler"])
    result_forecaster = get_series_from_quantity_or_sensor(
        variable_quantity=ref_forecaster,
        query_window=query_window,
        resolution=sensor.event_resolution,
        unit="kW",
        as_instantaneous_events=False,
    )
    assert isinstance(result_forecaster, pd.Series)
    assert result_forecaster.iloc[0] == pytest.approx(200.0)


def test_get_series_from_sensor_reference_default_fills_missing_values(fresh_db):
    """A SensorReference default fills query slots with no matching sensor belief."""
    query_window = (
        pd.Timestamp("2025-06-01 08:00:00+02:00"),
        pd.Timestamp("2025-06-01 08:30:00+02:00"),
    )
    source = DataSource(name="test-default-source", type="scheduler")
    fresh_db.session.add(source)
    asset_type = GenericAssetType(name="test-asset-type-default")
    fresh_db.session.add(asset_type)
    asset = GenericAsset(name="test-asset-default", generic_asset_type=asset_type)
    fresh_db.session.add(asset)
    sensor = Sensor(
        name="test-sensor-default",
        generic_asset=asset,
        event_resolution=timedelta(minutes=15),
        unit="MW",
    )
    fresh_db.session.add(sensor)
    fresh_db.session.flush()
    fresh_db.session.add(
        TimedBelief(
            event_start=query_window[0],
            belief_horizon=timedelta(0),
            event_value=0.1,
            source=source,
            sensor=sensor,
        )
    )
    fresh_db.session.commit()

    result = get_series_from_quantity_or_sensor(
        variable_quantity=SensorReference(sensor=sensor, default=ur.Quantity("1 MW")),
        query_window=query_window,
        resolution=sensor.event_resolution,
        unit="kW",
        as_instantaneous_events=False,
    )

    assert list(result) == pytest.approx([100.0, 1000.0])


def test_get_series_from_sensor_reference_sources_filter_integration(fresh_db):
    """A :class:`SensorReference` with ``sources`` returns only beliefs from the specified source.

    Two beliefs are stored for the same event from two different data sources. Querying via a
    :class:`SensorReference` with ``sources=[<one_source>]`` returns only the value associated
    with that source.
    """
    query_window = (
        pd.Timestamp("2025-06-01 10:00:00+02:00"),
        pd.Timestamp("2025-06-01 10:15:00+02:00"),
    )
    source_a = DataSource(name="test-source-a-ids", type="demo script")
    fresh_db.session.add(source_a)
    source_b = DataSource(name="test-source-b-ids", type="demo script")
    fresh_db.session.add(source_b)

    asset_type = GenericAssetType(name="test-asset-type-src-ids")
    fresh_db.session.add(asset_type)
    asset = GenericAsset(name="test-asset-src-ids", generic_asset_type=asset_type)
    fresh_db.session.add(asset)
    sensor = Sensor(
        name="test-sensor-src-ids",
        generic_asset=asset,
        event_resolution=timedelta(minutes=15),
        unit="kW",
    )
    fresh_db.session.add(sensor)
    fresh_db.session.flush()

    belief_a = TimedBelief(
        event_start=query_window[0],
        belief_horizon=timedelta(0),
        event_value=55.0,
        source=source_a,
        sensor=sensor,
    )
    fresh_db.session.add(belief_a)
    belief_b = TimedBelief(
        event_start=query_window[0],
        belief_horizon=timedelta(0),
        event_value=77.0,
        source=source_b,
        sensor=sensor,
    )
    fresh_db.session.add(belief_b)
    fresh_db.session.commit()

    ref = SensorReference(sensor=sensor, sources=[source_a])
    result = get_series_from_quantity_or_sensor(
        variable_quantity=ref,
        query_window=query_window,
        resolution=sensor.event_resolution,
        unit="kW",
        as_instantaneous_events=False,
    )
    assert isinstance(result, pd.Series)
    assert result.iloc[0] == pytest.approx(55.0)


def test_get_series_from_sensor_reference_source_account_filter_integration(fresh_db):
    """A :class:`SensorReference` with ``source_account`` returns only beliefs from the specified account's sources.

    Two beliefs are stored for the same event: one from a source linked to account A,
    and one from a source linked to account B. Querying with ``source_account=[account_a]``
    returns only the value associated with account A.
    """
    from flexmeasures.data.models.user import Account

    query_window = (
        pd.Timestamp("2025-06-01 14:00:00+02:00"),
        pd.Timestamp("2025-06-01 14:15:00+02:00"),
    )
    account_a = Account(name="test-account-a-src-acct")
    fresh_db.session.add(account_a)
    account_b = Account(name="test-account-b-src-acct")
    fresh_db.session.add(account_b)
    fresh_db.session.flush()

    source_a = DataSource(
        name="test-source-acct-a", type="demo script", account_id=account_a.id
    )
    fresh_db.session.add(source_a)
    source_b = DataSource(
        name="test-source-acct-b", type="demo script", account_id=account_b.id
    )
    fresh_db.session.add(source_b)

    asset_type = GenericAssetType(name="test-asset-type-src-acct")
    fresh_db.session.add(asset_type)
    asset = GenericAsset(name="test-asset-src-acct", generic_asset_type=asset_type)
    fresh_db.session.add(asset)
    sensor = Sensor(
        name="test-sensor-src-acct",
        generic_asset=asset,
        event_resolution=timedelta(minutes=15),
        unit="kW",
    )
    fresh_db.session.add(sensor)
    fresh_db.session.flush()

    belief_a = TimedBelief(
        event_start=query_window[0],
        belief_horizon=timedelta(0),
        event_value=33.0,
        source=source_a,
        sensor=sensor,
    )
    fresh_db.session.add(belief_a)
    belief_b = TimedBelief(
        event_start=query_window[0],
        belief_horizon=timedelta(0),
        event_value=66.0,
        source=source_b,
        sensor=sensor,
    )
    fresh_db.session.add(belief_b)
    fresh_db.session.commit()

    ref = SensorReference(sensor=sensor, source_account=[account_a])
    result = get_series_from_quantity_or_sensor(
        variable_quantity=ref,
        query_window=query_window,
        resolution=sensor.event_resolution,
        unit="kW",
        as_instantaneous_events=False,
    )
    assert isinstance(result, pd.Series)
    assert result.iloc[0] == pytest.approx(33.0)


def test_collect_flex_config_missing_sensor_raises(fresh_db):
    """Missing flex-model sensor IDs should raise a clear ValueError (GH-2250).

    Previously ``collect_flex_config`` did ``sensor.asset_id`` on a ``None``
    lookup result and raised ``AttributeError: 'NoneType' object has no
    attribute 'asset_id'``. Flex-context already validates via marshmallow;
    flex-model path should match that clarity.
    """
    asset_type = GenericAssetType(name="test-asset-type-missing-sensor")
    fresh_db.session.add(asset_type)
    asset = GenericAsset(
        name="test-asset-missing-sensor", generic_asset_type=asset_type
    )
    fresh_db.session.add(asset)
    fresh_db.session.commit()

    start = datetime(2023, 1, 1, tzinfo=ZoneInfo("UTC"))
    end = start + timedelta(hours=1)
    missing_id = 44207999

    scheduler = StorageScheduler(
        asset_or_sensor=asset,
        start=start,
        end=end,
        resolution=timedelta(hours=1),
        flex_model=[
            {
                "sensor": missing_id,
                "soc-at-start": "4 kWh",
                "roundtrip-efficiency": 0.9,
                "soc-min": "2 kWh",
            }
        ],
        flex_context={},
    )
    with pytest.raises(ValueError, match=f"No sensor found with ID {missing_id}"):
        scheduler.collect_flex_config()

    # Same clarity when resolving asset via state-of-charge sensor reference
    scheduler_soc = StorageScheduler(
        asset_or_sensor=asset,
        start=start,
        end=end,
        resolution=timedelta(hours=1),
        flex_model=[{"state-of-charge": {"sensor": missing_id}}],
        flex_context={},
    )
    with pytest.raises(ValueError, match=f"No sensor found with ID {missing_id}"):
        scheduler_soc.collect_flex_config()


def test_momentary_flex_fields_do_not_make_a_new_data_source(fresh_db):
    """A value describing one moment stays out of a scheduler's data source identity.

    A state of charge measured at the start of a schedule differs on every trigger,
    so recording it would make every schedule the work of a brand new data source.
    What the site and its devices can do is what tells one scheduler source from another.
    """
    asset_type = GenericAssetType(name="test-asset-type-momentary-config")
    fresh_db.session.add(asset_type)
    asset = GenericAsset(
        name="test-asset-momentary-config", generic_asset_type=asset_type
    )
    fresh_db.session.add(asset)
    fresh_db.session.commit()

    start = datetime(2023, 1, 1, tzinfo=ZoneInfo("UTC"))

    def source_for(soc_at_start: str, power_capacity: str = "2 MW"):
        scheduler = StorageScheduler(
            asset_or_sensor=asset,
            start=start,
            end=start + timedelta(hours=1),
            resolution=timedelta(hours=1),
            flex_model=[
                {
                    "soc-at-start": soc_at_start,
                    "soc-min": "0 kWh",
                    "power-capacity": power_capacity,
                }
            ],
            flex_context={},
        )
        return scheduler.data_source

    # Two schedules of the same device, from different states of charge
    assert source_for("4 kWh") == source_for("7 kWh")
    # ... but a device that can draw less power is a different configuration
    assert source_for("4 kWh") != source_for("4 kWh", power_capacity="1 MW")


def test_renaming_a_sensor_does_not_make_a_new_data_source(fresh_db):
    """A scheduler's data source records the sensors its config names by id, not by name.

    A caller which deserialized the flex config first, as ``flexmeasures add schedule`` does,
    hands the scheduler sensor objects rather than their ids.
    Recording how those print would tie the configuration to the sensor's name,
    so renaming a sensor would describe a different configuration, and two sensors sharing a name the same one.
    """
    asset_type = GenericAssetType(name="test-asset-type-renamed-sensor")
    fresh_db.session.add(asset_type)
    asset = GenericAsset(
        name="test-asset-renamed-sensor", generic_asset_type=asset_type
    )
    fresh_db.session.add(asset)
    price_sensor = Sensor(
        name="day-ahead prices",
        generic_asset=asset,
        event_resolution=timedelta(hours=1),
        unit="EUR/MWh",
    )
    fresh_db.session.add(price_sensor)
    fresh_db.session.commit()

    start = datetime(2023, 1, 1, tzinfo=ZoneInfo("UTC"))

    def source_now():
        scheduler = StorageScheduler(
            asset_or_sensor=asset,
            start=start,
            end=start + timedelta(hours=1),
            resolution=timedelta(hours=1),
            flex_model=[{"soc-min": "0 kWh", "power-capacity": "2 MW"}],
            # As a caller hands it over once deserialized: the sensor itself, not its id.
            flex_context={"consumption-price": price_sensor},
        )
        return scheduler.data_source

    before = source_now()
    price_sensor.name = "day-ahead prices (renamed)"
    fresh_db.session.commit()

    assert source_now() == before


def test_get_power_values_sign_conventions_and_source_filters(fresh_db):
    """The explicit sign convention wins; None defers to the sensor attribute;
    source filters on a SensorReference are honored.

    A single event stores 100 kW from a "scheduler" source (most recent belief) and
    200 kW from a "forecaster" source (an older belief). ``get_power_values`` returns
    MW, normalized to consumption-positive values.
    """
    from flexmeasures.data.models.planning.utils import get_power_values

    query_window = (
        pd.Timestamp("2025-06-01 08:00:00+02:00"),
        pd.Timestamp("2025-06-01 08:15:00+02:00"),
    )
    scheduler_source = DataSource(name="test-scheduler-gpv", type="scheduler")
    forecaster_source = DataSource(name="test-forecaster-gpv", type="forecaster")
    fresh_db.session.add_all([scheduler_source, forecaster_source])

    asset_type = GenericAssetType(name="test-asset-type-gpv")
    fresh_db.session.add(asset_type)
    asset = GenericAsset(name="test-asset-gpv", generic_asset_type=asset_type)
    fresh_db.session.add(asset)
    sensor = Sensor(
        name="test-sensor-gpv",
        generic_asset=asset,
        event_resolution=timedelta(minutes=15),
        unit="kW",
    )
    fresh_db.session.add(sensor)
    fresh_db.session.flush()
    fresh_db.session.add_all(
        [
            TimedBelief(
                event_start=query_window[0],
                belief_horizon=timedelta(0),
                event_value=100.0,
                source=scheduler_source,
                sensor=sensor,
            ),
            TimedBelief(
                event_start=query_window[0],
                belief_horizon=timedelta(hours=1),
                event_value=200.0,
                source=forecaster_source,
                sensor=sensor,
            ),
        ]
    )
    fresh_db.session.commit()

    def series(sensor_or_reference, consumption_is_positive=None):
        return get_power_values(
            query_window=query_window,
            resolution=sensor.event_resolution,
            beliefs_before=None,
            sensor=sensor_or_reference,
            consumption_is_positive=consumption_is_positive,
        )

    # Without source filters, the most recent belief (scheduler, 100 kW) is used.
    # Explicit sign conventions: consumption-positive data passes through,
    # production-positive data is flipped to the consumption-positive convention.
    assert series(sensor, consumption_is_positive=True)[0] == pytest.approx(0.1)
    assert series(sensor, consumption_is_positive=False)[0] == pytest.approx(-0.1)

    # None defers to the sensor's consumption_is_positive attribute (default False)
    assert series(sensor)[0] == pytest.approx(-0.1)
    sensor.attributes = {"consumption_is_positive": True}
    fresh_db.session.commit()
    assert series(sensor)[0] == pytest.approx(0.1)

    # A SensorReference's source filters reach the belief search
    reference = SensorReference(sensor=sensor, exclude_source_types=["scheduler"])
    assert series(reference, consumption_is_positive=True)[0] == pytest.approx(0.2)
    reference = SensorReference(sensor=sensor, source_types=["scheduler"])
    assert series(reference, consumption_is_positive=False)[0] == pytest.approx(-0.1)


def _sensor_with_readings(fresh_db, name: str, start, values, instantaneous=False):
    """Record readings on a new sensor, one per 15 minutes from ``start``, skipping None.

    The sensor records power in kW, or, if instantaneous, a state of charge in kWh.
    """
    source = DataSource(name=f"{name}-source", type="demo script")
    asset_type = GenericAssetType(name=f"{name}-asset-type")
    asset = GenericAsset(name=f"{name}-asset", generic_asset_type=asset_type)
    sensor = Sensor(
        name=name,
        generic_asset=asset,
        event_resolution=timedelta(minutes=0 if instantaneous else 15),
        unit="kWh" if instantaneous else "kW",
    )
    fresh_db.session.add_all([source, asset_type, asset, sensor])
    fresh_db.session.flush()
    fresh_db.session.add_all(
        [
            TimedBelief(
                event_start=start + i * timedelta(minutes=15),
                belief_horizon=timedelta(0),
                event_value=value,
                source=source,
                sensor=sensor,
            )
            for i, value in enumerate(values)
            if value is not None
        ]
    )
    fresh_db.session.commit()
    return sensor


def test_get_series_from_sensor_reference_applies_its_bounds(fresh_db):
    """Readings are snapped and clipped in the sensor's own unit, and a missing reading is still left to the default."""
    start = pd.Timestamp("2025-06-01 08:00:00+02:00")
    query_window = (start, start + timedelta(hours=1))
    sensor = _sensor_with_readings(
        fresh_db, "test-sensor-bounds", start, [-5.0, 0.05, 99.0, None]
    )

    def series(reference):
        return get_series_from_quantity_or_sensor(
            variable_quantity=reference,
            query_window=query_window,
            resolution=sensor.event_resolution,
            unit="MW",
            as_instantaneous_events=False,
        )

    unbounded = series(SensorReference(sensor=sensor, default=ur.Quantity("30 kW")))
    assert list(unbounded) == pytest.approx([-0.005, 0.00005, 0.099, 0.03])

    bounded = series(
        SensorReference(
            sensor=sensor,
            default=ur.Quantity("30 kW"),
            lower="0 kW",
            upper="0.02 MW",
            snap={"0 kW": ["0 kW", "0.1 kW"]},
        )
    )
    assert list(bounded) == pytest.approx([0.0, 0.0, 0.02, 0.03])


def test_get_power_values_applies_reference_bounds(fresh_db):
    """An inflexible device's readings are cleaned before the sign convention is applied."""
    from flexmeasures.data.models.planning.utils import get_power_values

    start = pd.Timestamp("2025-06-01 08:00:00+02:00")
    sensor = _sensor_with_readings(
        fresh_db, "test-sensor-gpv-bounds", start, [-5.0, 99.0]
    )
    reference = SensorReference(sensor=sensor, lower="0 kW", upper="20 kW")

    values = get_power_values(
        query_window=(start, start + timedelta(minutes=30)),
        resolution=sensor.event_resolution,
        beliefs_before=None,
        sensor=reference,
        consumption_is_positive=True,
    )

    assert list(values) == pytest.approx([0.0, 0.02])


def test_soc_at_start_applies_reference_bounds(fresh_db):
    """A state-of-charge reading outside the reference's bounds is clipped before it becomes the starting state of charge."""
    start = pd.Timestamp("2025-06-01 08:00:00+02:00")
    soc_sensor = _sensor_with_readings(
        fresh_db, "test-soc-bounds", start, [-3.0], instantaneous=True
    )
    scheduler = StorageScheduler(
        asset_or_sensor=soc_sensor.generic_asset,
        start=start,
        end=start + timedelta(hours=1),
        resolution=timedelta(minutes=15),
        flex_model=[],
        flex_context={},
    )

    unbounded = scheduler._resolve_soc_at_start_from_sensor(soc_sensor, flex_model={})
    bounded = scheduler._resolve_soc_at_start_from_sensor(
        SensorReference(sensor=soc_sensor, lower="0 kWh"), flex_model={}
    )

    assert unbounded == pytest.approx(-0.003)
    assert bounded == pytest.approx(0.0)


def test_collect_flex_config_resolves_references_whose_sensor_was_deleted(fresh_db):
    """A stored reference whose sensor was deleted stands in for its default, or is ignored without one, while a passed one is refused.

    Ignoring a flex-context field lets an ancestor's value for it apply, as if the asset did not set it.
    """
    asset_type = GenericAssetType(name="test-asset-type-unset-reference")
    fresh_db.session.add(asset_type)
    site = GenericAsset(
        name="test-site-unset-reference",
        generic_asset_type=asset_type,
        flex_context={"consumption-price": "20 EUR/MWh"},
    )
    fresh_db.session.add(site)
    fresh_db.session.flush()
    building = GenericAsset(
        name="test-building-unset-reference",
        generic_asset_type=asset_type,
        parent_asset_id=site.id,
        flex_context={
            "production-price": {
                "sensor": None,
                "default": "10 EUR/MWh",
                "lower": "0 EUR/MWh",
            },
            "consumption-price": {"sensor": None, "upper": "100 EUR/MWh"},
        },
        flex_model={
            "soc-min": {"sensor": None, "default": "1 kWh"},
            "soc-max": {"sensor": None, "source-types": ["user"]},
        },
    )
    fresh_db.session.add(building)
    fresh_db.session.commit()

    assert building.get_flex_context_with_provenance()["consumption-price"] == dict(
        value="20 EUR/MWh", asset=site
    )

    start = datetime(2023, 1, 1, tzinfo=ZoneInfo("UTC"))
    end = start + timedelta(hours=1)
    scheduler = StorageScheduler(
        asset_or_sensor=building,
        start=start,
        end=end,
        resolution=timedelta(hours=1),
        flex_model={},
        flex_context={},
    )
    scheduler.collect_flex_config()
    assert scheduler.flex_context == {
        "production-price": "10 EUR/MWh",
        "consumption-price": "20 EUR/MWh",
    }
    assert scheduler.flex_model == [{"asset": building.id, "soc-min": "1 kWh"}]

    scheduler = StorageScheduler(
        asset_or_sensor=building,
        start=start,
        end=end,
        resolution=timedelta(hours=1),
        flex_model={},
        flex_context={"production-price": {"sensor": None, "default": "10 EUR/MWh"}},
    )
    with pytest.raises(ValidationError, match="has no sensor"):
        scheduler.collect_flex_config()


def _charger_with_stored_stock(fresh_db):
    """Make a charger asset with two power sensors and a state-of-charge sensor, and store a stock on it."""
    asset_type = GenericAssetType(name="test-charger-type-stored-stock")
    asset = GenericAsset(
        name="test-charger-stored-stock", generic_asset_type=asset_type
    )
    fresh_db.session.add_all([asset_type, asset])
    fresh_db.session.flush()
    power = Sensor(
        name="power",
        unit="kW",
        event_resolution=timedelta(minutes=15),
        generic_asset=asset,
    )
    power_2 = Sensor(
        name="power 2",
        unit="kW",
        event_resolution=timedelta(minutes=15),
        generic_asset=asset,
    )
    soc = Sensor(
        name="state of charge",
        unit="kWh",
        event_resolution=timedelta(0),
        generic_asset=asset,
    )
    fresh_db.session.add_all([power, power_2, soc])
    fresh_db.session.flush()
    asset.flex_model = {
        "state-of-charge": {"sensor": soc.id},
        "soc-min": "0 kWh",
        "soc-max": "60 kWh",
        "power-capacity": "11 kW",
    }
    fresh_db.session.commit()
    return asset, power, power_2, soc


def _deserialized_scheduler(asset, flex_model: list[dict]) -> StorageScheduler:
    """Make a scheduler for the asset and check its configuration, which classifies its devices into stocks."""
    start = datetime(2026, 1, 1, tzinfo=ZoneInfo("Europe/Amsterdam"))
    scheduler = StorageScheduler(
        asset_or_sensor=asset,
        start=start,
        end=start + timedelta(hours=8),
        resolution=timedelta(minutes=15),
        flex_model=flex_model,
        flex_context={"consumption-price": "10 EUR/MWh"},
    )
    scheduler.deserialize_config()
    return scheduler


def test_stored_stock_goes_to_one_of_two_charging_sessions(fresh_db):
    """Two charging sessions on a charger that stores a state-of-charge sensor are two stocks (GH-2980).

    Each session gives SoC fields of its own, so only the first takes the stored stock,
    rather than both defining the stock of the stored state-of-charge sensor and failing validation.
    """
    asset, power, _, soc = _charger_with_stored_stock(fresh_db)
    scheduler = _deserialized_scheduler(
        asset,
        [
            {
                "sensor": power.id,
                "soc-at-start": "10 kWh",
                "soc-targets": [
                    {"datetime": "2026-01-01T03:00+01:00", "value": "40 kWh"}
                ],
            },
            {
                "sensor": power.id,
                "soc-at-start": "0 kWh",
                "soc-targets": [
                    {"datetime": "2026-01-01T07:00+01:00", "value": "30 kWh"}
                ],
            },
        ],
    )
    live, expected = scheduler.device_inventory.devices
    assert live.stock_key == soc.id
    assert expected.stock_key < 0  # a stock of its own
    assert "soc_max" in live.flex_model
    assert "soc_max" not in expected.flex_model


def test_stored_stock_is_shared_by_devices_without_soc_fields(fresh_db):
    """A second device of the asset, giving no SoC fields of its own, shares the stored stock.

    The stored soc-* fields go to one device only, so they do not make two entries define the shared stock.
    """
    asset, power, power_2, soc = _charger_with_stored_stock(fresh_db)
    scheduler = _deserialized_scheduler(
        asset,
        [
            {"sensor": power.id, "soc-at-start": "10 kWh"},
            {"sensor": power_2.id},
        ],
    )
    assert [device.stock_key for device in scheduler.device_inventory.devices] == [
        soc.id,
        soc.id,
    ]
    assert scheduler.device_inventory.stock_params(soc.id)["soc_max"] is not None


def test_stored_stock_skips_an_entry_with_its_own_state_of_charge(fresh_db):
    """An entry defining its own state-of-charge takes none of the stored stock, which goes to the next entry instead."""
    asset, power, power_2, soc = _charger_with_stored_stock(fresh_db)
    own_soc = Sensor(
        name="own state of charge",
        unit="kWh",
        event_resolution=timedelta(0),
        generic_asset=asset,
    )
    fresh_db.session.add(own_soc)
    fresh_db.session.commit()
    scheduler = _deserialized_scheduler(
        asset,
        [
            {
                "sensor": power.id,
                "state-of-charge": {"sensor": own_soc.id},
                "soc-at-start": "5 kWh",
            },
            {"sensor": power_2.id, "soc-at-start": "10 kWh"},
        ],
    )
    own, other = scheduler.device_inventory.devices
    assert own.stock_key == own_soc.id
    assert "soc_max" not in own.flex_model
    assert other.stock_key == soc.id
    assert "soc_max" in other.flex_model
