"""Lazy suggestions and narrowly scoped defaults for the manual scheduling dialog."""

from datetime import timedelta
from math import isfinite
from zoneinfo import ZoneInfo

from flask import url_for
from marshmallow import ValidationError
from sqlalchemy import or_, select
from timely_beliefs.utils import add_resolution
from flask_security import current_user

from flexmeasures.data import db
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.models.planning.storage import (
    nearest_soc_belief,
    soc_lookup_radius,
    storage_asset_types,
)
from flexmeasures.data.models.time_series import Sensor, TimedBelief
from flexmeasures.data.queries.utils import event_end
from flexmeasures.data.schemas.units import QuantityField
from flexmeasures.ui.utils.auth_utils import user_can_access
from flexmeasures.utils.time_utils import server_now
from flexmeasures.utils.unit_utils import is_energy_price_unit


def sensor_option(sensor):
    return dict(
        id=sensor.id,
        name=sensor.name,
        unit=sensor.unit,
        url=url_for("SensorUI:get", id=sensor.id),
    )


def last_price_end(sensor, start_time, end_time, belief_time):
    """Find the end of the latest known price event within the schedule period."""
    resolution = sensor.event_resolution
    if resolution <= timedelta(0):
        return None
    beliefs = sensor.search_beliefs(
        event_starts_after=start_time,
        event_ends_before=end_time,
        beliefs_before=belief_time,
    )
    if beliefs.empty:
        return None
    return add_resolution(
        beliefs.index.get_level_values("event_start").max(),
        resolution,
        sensor.timezone,
    )


def price_option(sensor, start_time, end_time, belief_time):
    """Describe a readable price sensor with at least one usable event."""
    if not user_can_access(sensor, "read"):
        return None
    last_end = last_price_end(sensor, start_time, end_time, belief_time)
    if last_end is None:
        return None
    return dict(
        **sensor_option(sensor),
        price_ends_at=last_end.isoformat() if last_end < end_time else None,
    )


def readable_price_candidates(start_time, end_time):
    """Filter price candidates by readable organisation and event window in SQL."""
    account_ids = [current_user.account_id]
    if current_user.has_role("consultant"):
        account_ids.extend(
            client.id for client in current_user.account.get_all_client_accounts()
        )
    scope = or_(
        GenericAsset.account_id.in_(account_ids), GenericAsset.account_id.is_(None)
    )
    if current_user.has_role("admin"):
        scope = True
    unit_query = (
        select(Sensor.unit)
        .join(GenericAsset, Sensor.generic_asset_id == GenericAsset.id)
        .where(scope)
        .distinct()
    )
    price_units = [
        unit for unit in db.session.scalars(unit_query) if is_energy_price_unit(unit)
    ]
    if not price_units:
        return []
    candidate_ids = (
        select(Sensor.id)
        .join(GenericAsset, Sensor.generic_asset_id == GenericAsset.id)
        .join(TimedBelief, TimedBelief.sensor_id == Sensor.id)
        .where(
            scope,
            Sensor.unit.in_(price_units),
            TimedBelief.event_start < end_time,
            event_end(TimedBelief.event_start, Sensor) > start_time,
        )
        .distinct()
    )
    return db.session.scalars(
        select(Sensor).where(Sensor.id.in_(candidate_ids)).order_by(Sensor.id.desc())
    )


def power_capacity_option(model, context):
    """Show the effective power limit and its source before it is overridden."""
    capacity_keys = (
        ("power-capacity", "this asset’s power-capacity"),
        ("consumption-capacity", "this asset’s consumption-capacity"),
        ("production-capacity", "this asset’s production-capacity"),
    )
    capacity, source = next(
        (
            (model[key], label)
            for key, label in capacity_keys
            if model.get(key) is not None
        ),
        (context.get("site-power-capacity"), "inherited site-power-capacity"),
    )
    try:
        capacity_kw = QuantityField("kW", return_magnitude=True).deserialize(capacity)
    except ValidationError:
        capacity_kw = None
    return capacity, capacity_kw, source if capacity is not None else None


def consumption_price_options(context, start_time, end_time, selected_price_id):
    """Find the configured consumption price and any available alternatives."""
    belief_time = server_now()
    consumption_price = context.get("consumption-price")
    if consumption_price is None and context.get("consumption-price-sensor"):
        consumption_price = {"sensor": context["consumption-price-sensor"]}
    price_available = True
    price_ends_at = None
    consumption_price_sensor = None
    if isinstance(consumption_price, dict) and "sensor" in consumption_price:
        sensor = db.session.get(Sensor, consumption_price["sensor"])
        if sensor and user_can_access(sensor, "read") and sensor.measures_energy_price:
            consumption_price_sensor = sensor_option(sensor)
        last_end = (
            last_price_end(sensor, start_time, end_time, belief_time)
            if consumption_price_sensor
            else None
        )
        price_available = last_end is not None
        if last_end is not None and last_end < end_time:
            price_ends_at = last_end.isoformat()
    prices = []
    configured_price_id = (
        consumption_price_sensor["id"] if consumption_price_sensor else None
    )
    if selected_price_id is not None and selected_price_id != configured_price_id:
        selected = db.session.get(Sensor, selected_price_id)
        if selected and selected.measures_energy_price:
            option = price_option(selected, start_time, end_time, belief_time)
            if option:
                prices.append(option)
    if consumption_price is None or not price_available or price_ends_at:
        for sensor in readable_price_candidates(start_time, end_time):
            if sensor.id in (configured_price_id, selected_price_id):
                continue
            option = price_option(sensor, start_time, end_time, belief_time)
            if option:
                prices.append(option)
            if len(prices) == 10:
                break
    return dict(
        price_sensors=prices,
        consumption_price=consumption_price,
        consumption_price_sensor=consumption_price_sensor,
        price_available=price_available,
        price_ends_at=price_ends_at,
    )


def schedule_options(asset, start_time, end_time, selected_price_id=None):
    """Find readable candidates only when the dialog requests them."""
    context = asset.get_flex_context()
    prices = consumption_price_options(context, start_time, end_time, selected_price_id)
    power_sensors = [
        sensor
        for sensor in asset.sensors
        if sensor.measures_power and user_can_access(sensor, "read")
    ]
    lookup_radius = (
        soc_lookup_radius(power_sensors[0].event_resolution)
        if len(power_sensors) == 1
        else None
    )
    soc_sensors = soc_options(asset, start_time, lookup_radius)
    model = asset.flex_model
    configured_soc = model.get("state-of-charge")
    configured_soc_sensor = (
        configured_soc.get("sensor") if isinstance(configured_soc, dict) else None
    )
    configured_soc_available = configured_soc is not None and (
        configured_soc_sensor is None
        or any(
            option["id"] == configured_soc_sensor and option["sensor_usable"]
            for option in soc_sensors
        )
    )
    capacity, capacity_kw, capacity_source = power_capacity_option(model, context)
    try:
        soc_max = QuantityField("kWh", return_magnitude=True).deserialize(
            model.get("soc-max")
        )
    except ValidationError:
        soc_max = None
    return dict(
        power_sensors=[sensor_option(sensor) for sensor in power_sensors],
        **prices,
        power_capacity=capacity,
        power_capacity_kw=capacity_kw,
        power_capacity_source=capacity_source,
        soc_min=model.get("soc-min"),
        is_storage=asset.asset_type.name in storage_asset_types,
        soc_sensors=soc_sensors,
        soc_max=soc_max,
        configured_soc_sensor=configured_soc_sensor,
        requires_soc=(
            asset.asset_type.name in storage_asset_types
            and model.get("soc-at-start") is None
            and not configured_soc_available
        ),
        timezone=asset.timezone,
        can_save=user_can_access(asset, "edit-flex-config"),
        can_create_demo_prices=user_can_access(asset, "edit-sensors"),
    )


def soc_options(asset, start_time, lookup_radius):
    """Offer nearby SoC sensor readings or older snapshots for manual use.

    The scheduler's own plan is left out: after a run it lands on the same sensor, but it is not a reading to start from.
    """
    soc_sensors = []
    configured_soc = asset.flex_model.get("state-of-charge")
    configured_id = (
        configured_soc.get("sensor") if isinstance(configured_soc, dict) else None
    )
    candidates = list(asset.sensors)
    if configured_id and all(s.id != configured_id for s in candidates):
        configured_sensor = db.session.get(Sensor, configured_id)
        if configured_sensor:
            candidates.insert(0, configured_sensor)
    for sensor in sorted(candidates, key=lambda s: s.id != configured_id):
        if (
            not user_can_access(sensor, "read")
            or sensor.event_resolution != timedelta(0)
            or not (sensor.measures_energy or sensor.unit == "%")
        ):
            continue
        recent = (
            nearest_soc_belief(
                sensor, start_time, lookup_radius, exclude_source_types=["scheduler"]
            )
            if lookup_radius is not None
            else None
        )
        if recent is not None and isfinite(recent["event_value"]):
            value, event_start = recent["event_value"], recent["event_start"]
            sensor_usable = True
        else:
            historical = db.session.scalars(
                select(TimedBelief)
                .join(DataSource, TimedBelief.source_id == DataSource.id)
                .where(
                    TimedBelief.sensor_id == sensor.id,
                    DataSource.type != "scheduler",
                    TimedBelief.event_start >= start_time - timedelta(days=7),
                    TimedBelief.event_start <= start_time,
                )
                .order_by(
                    TimedBelief.event_start.desc(), TimedBelief.belief_horizon.asc()
                )
                .limit(1)
            ).first()
            if historical is None or not isfinite(historical.event_value):
                continue
            value, event_start = historical.event_value, historical.event_start
            sensor_usable = False

        unit = sensor.unit
        if unit == "%":
            try:
                maximum = QuantityField("kWh", return_magnitude=True).deserialize(
                    asset.flex_model.get("soc-max")
                )
            except ValidationError:
                continue
            if not isfinite(maximum) or maximum <= 0:
                continue
            value = value / 100 * maximum
            unit = "kWh"
        option = sensor_option(sensor)
        option["unit"] = unit
        soc_sensors.append(
            dict(
                **option,
                value=value,
                event_start=event_start.astimezone(
                    ZoneInfo(sensor.timezone)
                ).isoformat(),
                timezone=sensor.timezone,
                sensor_usable=sensor_usable,
            )
        )
    return soc_sensors
