"""Devices which announce themselves to a connector, and get an asset once an admin of the organisation approves them.

Some devices show up by themselves, such as a charge point which sends an OCPP boot notification, or an EEBUS device on the network.
Its connector then announces the device, with the asset and sensors it proposes for it (``announce_devices``),
and starts to record data for it once an admin approved it, on the Connectors page of the asset the connector was added to.
A connector whose admin set it to do so gets its devices approved right away.
Devices which are paired by a code need none of this, as whoever handed out the code agreed to the device already.

A connector learns of a decision at its next check-in, which says when the last one was made (``ConnectorRegistration.devices_decided_at``),
after which it asks for the state of its devices.

This keeps devices from getting an asset unasked. It does not keep a connector from adding assets with the API,
which its user may do as a member of the organisation.
"""

from __future__ import annotations

from typing import Any

from flask import current_app
from sqlalchemy import func, select

from flexmeasures.data import db
from flexmeasures.data.models.announced_devices import AnnouncedDevice
from flexmeasures.data.models.audit_log import AssetAuditLog
from flexmeasures.data.models.connector_registrations import ConnectorRegistration
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.schemas.announced_devices import DeviceTemplateSchema
from flexmeasures.data.services.generic_assets import create_asset
from flexmeasures.data.services.plan_quotas import PlanQuotaExceeded
from flexmeasures.utils.time_utils import get_timezone, server_now

#: The most devices one connector can announce, so that a faulty one does not fill the database.
MAX_DEVICES_PER_CONNECTOR = 1000


class DeviceNotApproved(ValueError):
    """A device could not be approved, for a reason to show to the user."""


class TooManyDevices(ValueError):
    """A connector announced more devices than it can have."""


def device_state(device: AnnouncedDevice) -> dict[str, Any]:
    """What a connector gets to know of a device it announced: its status, and once approved, its asset and the IDs of its sensors by name."""
    asset = device.asset if device.current_status == "approved" else None
    return {
        "protocol": device.protocol,
        "identifier": device.identifier,
        "status": device.current_status,
        "asset-id": asset.id if asset is not None else None,
        "sensors": (
            {sensor.name: sensor.id for sensor in asset.sensors}
            if asset is not None
            else {}
        ),
    }


def devices_of(registration: ConnectorRegistration) -> list[AnnouncedDevice]:
    """The devices which this connector announced, in order of their first announcement."""
    return list(
        db.session.scalars(
            select(AnnouncedDevice)
            .filter_by(registration_id=registration.id)
            .order_by(AnnouncedDevice.id)
        )
    )


def announce_devices(
    registration: ConnectorRegistration, announcements: list[dict]
) -> list[AnnouncedDevice]:
    """Record the devices which a connector heard from, and approve the new ones right away if the connector is set to do so.

    A device announced before keeps its status; its details and template are replaced, and matter only until it is approved.
    So a rejected device stays rejected.
    Does not commit.

    :param announcements:   As loaded by ``DeviceAnnouncementSchema``.
    :raises TooManyDevices: When the connector would have too many devices.
    """
    # One request per connector at a time, so that two of them do not both add the same device.
    # Only lock the connector itself, as its user may be loaded in the same query, by an outer join, which Postgres cannot lock.
    db.session.refresh(registration, with_for_update={"of": ConnectorRegistration})
    now = server_now()
    known = {
        (device.protocol, device.identifier): device
        for device in devices_of(registration)
    }
    devices: dict[tuple[str, str], AnnouncedDevice] = {}
    for announcement in announcements:
        key = (announcement["protocol"], announcement["identifier"])
        device = known.get(key)
        if device is None:
            if len(known) >= MAX_DEVICES_PER_CONNECTOR:
                raise TooManyDevices(
                    f"A connector can announce at most {MAX_DEVICES_PER_CONNECTOR} devices."
                )
            device = AnnouncedDevice(
                registration=registration,
                protocol=key[0],
                identifier=key[1],
                status="pending",
                first_seen_at=now,
            )
            known[key] = device
            db.session.add(device)
        device.details = announcement["details"]
        device.template = announcement["template"]
        device.last_seen_at = now
        devices[key] = device
    db.session.flush()
    if registration.approves_devices_automatically:
        for device in devices.values():
            # An approved device whose asset was deleted is left to the admins, as one of them may have done so on purpose.
            if device.status == "pending":
                _approve_automatically(device)
    return list(devices.values())


def _approve_automatically(device: AnnouncedDevice) -> None:
    """Approve a device without asking, or else leave it to an admin."""
    try:
        with db.session.begin_nested():
            approve_device(device, automatically=True)
    except DeviceNotApproved as exc:
        current_app.logger.info(
            f"Left {device.protocol} device '{device.identifier}' of connector {device.registration_id} for an admin to approve: {exc}"
        )


def possible_parents(registration: ConnectorRegistration) -> list[GenericAsset]:
    """Where a connector's devices can go: the asset it was added to, or an asset below that, of the same organisation."""
    asset = registration.asset
    if asset is None:
        return []
    return [asset] + sorted(
        (
            descendant
            for descendant in asset.offspring
            if descendant.account_id == asset.account_id
        ),
        key=lambda descendant: (descendant.name.lower(), descendant.id),
    )


def approve_device(
    device: AnnouncedDevice,
    name: str | None = None,
    parent_asset: GenericAsset | None = None,
    automatically: bool = False,
) -> GenericAsset:
    """Create the asset and sensors which the connector proposed for the device, and mark the device approved.

    If the device got an asset by way of an earlier connector of the same asset, which was removed since, it keeps that asset and its data.
    A rejected device can still be approved. Does not commit.

    :param name:               A name for the asset, instead of the one which the connector proposed.
    :param parent_asset:       One of the ``possible_parents``; by default, the asset which the connector was added to.
    :param automatically:      Whether nobody was asked, for the audit log.
    :raises DeviceNotApproved: When the device has an asset already, or cannot get one.
    """
    _lock(device)
    registration = device.registration
    if device.current_status == "approved":
        raise DeviceNotApproved("This device is approved already.")
    parents = possible_parents(registration)
    if not parents:
        raise DeviceNotApproved(
            "The asset which this connector was added to does not exist anymore, so there is no place for its devices."
        )
    parent_asset = parent_asset or parents[0]
    if parent_asset not in parents:
        raise DeviceNotApproved(
            f"The device can only go under {parents[0].name}, or an asset below it."
        )
    template, errors = _load_template(device)
    if errors:
        raise DeviceNotApproved(
            f"What the connector proposed for this device cannot be used on this server: {errors}"
        )
    asset = _earlier_asset(device, parents)
    how = "Linked"
    if asset is None:
        how = "Added"
        asset = _create_device_asset(device, template, name, parent_asset)
    _add_missing_sensors(asset, template["sensors"])
    device.asset = asset
    device.status = "approved"
    _decided(device)
    AssetAuditLog.add_record(
        asset,
        f"{how} asset '{asset.name}' to {device.protocol} device '{device.identifier}'"
        f" of connector '{registration.name}'{', which approves devices automatically' if automatically else ''}: {asset.id}",
    )
    db.session.flush()
    return asset


def reject_device(device: AnnouncedDevice) -> None:
    """Have a device not get an asset, and not ask for one again. Does not commit.

    :raises DeviceNotApproved: When the device has an asset already.
    """
    _lock(device)
    if device.current_status == "approved":
        raise DeviceNotApproved("This device is approved already.")
    device.status = "rejected"
    _decided(device)
    if device.registration.asset is not None:
        AssetAuditLog.add_record(
            device.registration.asset,
            f"Rejected {device.protocol} device '{device.identifier}' of connector '{device.registration.name}'",
        )
    db.session.flush()


def _lock(device: AnnouncedDevice) -> None:
    """Have others wait who want to change this device: its connector first and then the device, as in announce_devices, so that the two do not end up waiting for each other."""
    # Only lock the connector, as refreshing it would also have its assets looked up again for each device.
    db.session.execute(
        select(ConnectorRegistration.id)
        .filter_by(id=device.registration_id)
        .with_for_update()
    )
    db.session.refresh(device, with_for_update=True)


def _decided(device: AnnouncedDevice) -> None:
    """Note when this was decided, also for the connector to hear at its next check-in."""
    device.decided_at = server_now()
    device.registration.devices_decided_at = device.decided_at


def _load_template(device: AnnouncedDevice) -> tuple[dict, dict]:
    """The template and what is wrong with it, such as an asset type which was deleted since the device was announced."""
    schema = DeviceTemplateSchema()
    errors = schema.validate(device.template)
    return ({} if errors else schema.load(device.template)), errors


def _earlier_asset(
    device: AnnouncedDevice, parents: list[GenericAsset]
) -> GenericAsset | None:
    """The asset which this device got by way of a removed connector, if it still sits where the devices of this connector go."""
    return db.session.scalar(
        select(GenericAsset)
        .join(AnnouncedDevice, AnnouncedDevice.asset_id == GenericAsset.id)
        .join(
            ConnectorRegistration,
            AnnouncedDevice.registration_id == ConnectorRegistration.id,
        )
        .filter(
            AnnouncedDevice.protocol == device.protocol,
            AnnouncedDevice.identifier == device.identifier,
            AnnouncedDevice.status == "approved",
            ConnectorRegistration.status == "revoked",
            GenericAsset.id.in_([parent.id for parent in parents[1:]]),
        )
        .order_by(AnnouncedDevice.decided_at.desc())
        .limit(1)
    )


def _create_device_asset(
    device: AnnouncedDevice,
    template: dict,
    name: str | None,
    parent_asset: GenericAsset,
) -> GenericAsset:
    name = name or template.get("name") or f"{device.protocol} {device.identifier}"[:80]
    if len(name) > 80:
        raise DeviceNotApproved("The name of an asset can have at most 80 characters.")
    if db.session.scalar(
        select(func.count())
        .select_from(GenericAsset)
        .filter_by(name=name, parent_asset_id=parent_asset.id)
    ):
        raise DeviceNotApproved(
            f"There is an asset named '{name}' under {parent_asset.name} already. Give this one another name."
        )
    asset_type_id = db.session.scalar(
        select(GenericAssetType.id).filter_by(name=template["asset_type"]).limit(1)
    )
    try:
        return create_asset(
            dict(
                name=name,
                generic_asset_type_id=asset_type_id,
                account_id=parent_asset.account_id,
                parent_asset_id=parent_asset.id,
                latitude=parent_asset.latitude,
                longitude=parent_asset.longitude,
                attributes=template["attributes"],
                flex_model=template["flex_model"],
            )
        )
    except PlanQuotaExceeded as exc:
        raise DeviceNotApproved(str(exc)) from exc


def _add_missing_sensors(asset: GenericAsset, sensor_templates: list[dict]) -> None:
    existing = {sensor.name for sensor in asset.sensors}
    for sensor_template in sensor_templates:
        if sensor_template["name"] in existing:
            continue
        db.session.add(
            Sensor(
                name=sensor_template["name"],
                generic_asset=asset,
                unit=sensor_template["unit"],
                event_resolution=sensor_template["event_resolution"],
                timezone=sensor_template.get("timezone", str(get_timezone())),
                attributes=sensor_template["attributes"],
            )
        )
    db.session.flush()
