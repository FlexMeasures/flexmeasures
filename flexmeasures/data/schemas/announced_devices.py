"""Schemas for the devices which a connector announces, and for the asset it proposes for each."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytz
from marshmallow import Schema, ValidationError, fields, validate, validates
from sqlalchemy import select

from flexmeasures.data import db
from flexmeasures.data.models.generic_assets import GenericAssetType
from flexmeasures.data.schemas.scheduling.storage import DBStorageFlexModelSchema
from flexmeasures.data.schemas.times import DurationField
from flexmeasures.utils.unit_utils import is_valid_unit

#: The most devices in one request, and the most sensors for one device.
MAX_DEVICES_PER_REQUEST = 100
MAX_SENSORS_PER_DEVICE = 50


class TextField(fields.Str):
    """Text which can be shown on a page and stored in the database, so without control characters."""

    def _deserialize(self, value, attr, data, **kwargs) -> str:
        text = super()._deserialize(value, attr, data, **kwargs).strip()
        if not text.isprintable():
            raise ValidationError("Use printable characters only.")
        return text


class DetailsField(fields.Dict):
    """A JSON object which the database can store, so without NaN, null characters and halves of characters."""

    def __init__(self, **kwargs):
        super().__init__(keys=fields.Str(), **kwargs)

    def _deserialize(self, value, attr, data, **kwargs) -> dict:
        details = super()._deserialize(value, attr, data, **kwargs)
        try:
            text = json.dumps(details, ensure_ascii=False, allow_nan=False)
            text.encode()
        except (RecursionError, ValueError) as exc:
            raise ValidationError("Not a JSON object which can be stored.") from exc
        if "\\u0000" in text:
            raise ValidationError("Not a JSON object which can be stored.")
        return details


def _refers_to_sensors(value: Any) -> bool:
    if isinstance(value, dict):
        return any(
            key in ("sensor", "sensors") or _refers_to_sensors(item)
            for key, item in value.items()
        )
    return isinstance(value, list) and any(_refers_to_sensors(item) for item in value)


class SensorTemplateSchema(Schema):
    """One sensor to create on the asset of an approved device."""

    name = TextField(required=True, validate=validate.Length(min=1, max=120))
    unit = TextField(required=True, validate=validate.Length(max=80))
    event_resolution = DurationField(required=True, data_key="event-resolution")
    timezone = fields.Str(required=False, validate=validate.OneOf(pytz.all_timezones))
    attributes = DetailsField(load_default=dict)

    @validates("unit")
    def validate_unit(self, unit: str, **kwargs):
        if not is_valid_unit(unit):
            raise ValidationError(f"Unit '{unit}' cannot be handled.")

    @validates("event_resolution")
    def validate_event_resolution(self, event_resolution, **kwargs):
        if (
            not isinstance(event_resolution, timedelta)
            or event_resolution < timedelta()
        ):
            raise ValidationError(
                "Use a fixed duration which is not negative, such as PT15M."
            )


class DeviceTemplateSchema(Schema):
    """The asset and sensors which a connector proposes for a device.

    The asset type is given by name, as a connector does not know the IDs on this server, and has to exist.
    """

    asset_type = fields.Str(required=True, data_key="asset-type")
    name = TextField(required=False, validate=validate.Length(min=1, max=80))
    attributes = DetailsField(load_default=dict)
    flex_model = DetailsField(load_default=dict, data_key="flex-model")
    sensors = fields.List(
        fields.Nested(SensorTemplateSchema),
        load_default=list,
        validate=validate.Length(max=MAX_SENSORS_PER_DEVICE),
    )

    @validates("asset_type")
    def validate_asset_type(self, asset_type: str, **kwargs):
        if (
            not asset_type.isprintable()
            or db.session.scalar(
                select(GenericAssetType.id).filter_by(name=asset_type).limit(1)
            )
            is None
        ):
            raise ValidationError("There is no such asset type on this server.")

    @validates("flex_model")
    def validate_flex_model(self, flex_model: dict, **kwargs):
        # Whoever approves the device may have access to sensors which the connector has no access to.
        if _refers_to_sensors(flex_model):
            raise ValidationError(
                "Refer to no sensors here. Once the device is approved, set those on its asset."
            )
        # As when somebody edits the flex-model of an asset.
        errors = DBStorageFlexModelSchema().validate(flex_model)
        if errors:
            raise ValidationError(errors)

    @validates("sensors")
    def validate_sensors(self, sensors: list[dict], **kwargs):
        names = [sensor["name"] for sensor in sensors]
        if len(set(names)) < len(names):
            raise ValidationError("Give each sensor a name of its own.")


class DeviceAnnouncementSchema(Schema):
    """One device which a connector announces.

    The template is kept as it was sent, and loaded again on approval, but checked right away, so that the connector learns of a mistake.
    """

    protocol = TextField(required=True, validate=validate.Length(min=1, max=40))
    identifier = TextField(required=True, validate=validate.Length(min=1, max=255))
    details = DetailsField(load_default=dict)
    template = DetailsField(required=True)

    @validates("template")
    def validate_template(self, template: dict, **kwargs):
        errors = DeviceTemplateSchema().validate(template)
        if errors:
            raise ValidationError(errors)


class DeviceAnnouncementsSchema(Schema):
    """The devices which a connector announces in one request."""

    devices = fields.List(
        fields.Nested(DeviceAnnouncementSchema),
        required=True,
        validate=validate.Length(min=1, max=MAX_DEVICES_PER_REQUEST),
    )
