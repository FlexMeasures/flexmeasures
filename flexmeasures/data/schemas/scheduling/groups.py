"""Schema for referencing a group of devices whose aggregate power is constrained.

Kept in its own module (rather than in ``storage.py``) so that the storage flex-model schemas, the flex-context's commitments and the aggregator reporter can all reference a group,
without ``schemas/scheduling/__init__.py`` having to import ``storage.py`` (which would create an import cycle).
An inflexible device joins a group through its own flex-model entry (``inflexible-consumption`` or ``inflexible-production`` with a ``group``);
the flex-context's inflexible-device lists describe the connection's base load and reference no group.
"""

from __future__ import annotations

from fractions import Fraction
from typing import Any

from marshmallow import fields, validates_schema, ValidationError

from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.schemas.generic_assets import GenericAssetIdField
from flexmeasures.data.schemas.sensors import (
    SensorIdField,
    SensorReference,
    SharedSensorReferenceSchema,
)
from flexmeasures.utils.unit_utils import is_power_unit, parse_share


def validate_group_sensor_is_power_sensor(group: dict | list[dict]):
    """Check that each sensor referenced by the `group` field measures power."""
    for reference in group if isinstance(group, list) else [group]:
        sensor = reference.get("sensor")
        if isinstance(sensor, (Sensor, SensorReference)) and not is_power_unit(
            sensor.unit
        ):
            raise ValidationError(
                "The `group` field must reference a sensor with a power unit.",
                field_name="group",
            )


class GroupReferenceSchema(SharedSensorReferenceSchema):
    """Reference to a group of devices whose aggregate power is constrained.

    Accepts exactly one of (the ``asset`` form is the recommended one):
      - ``{"asset": <id>}``: the group is identified by the flex-model entry on this
        asset (typically a sub-EMS/asset in the tree). Such a group entry defines no
        power sensor of its own; instead it may define ``consumption`` and/or
        ``production`` output sensors on which the group's aggregate power gets saved,
        following the usual output-sensor conventions.
      - ``{"sensor": <id>}``: the group's aggregate power is stored on this power sensor
        (the sensor must itself carry a flex-model entry defining the group's
        constraints).

    Inherits from ``SharedSensorReferenceSchema`` (not ``SensorReferenceSchema``) so it
    accepts only ``sensor``/``asset`` -- a group is a device-group identifier, not a
    belief-query reference, so the ``source-*`` filter fields do not apply.
    """

    class Meta:
        description = (
            "Reference to a group of devices whose aggregate power is constrained."
        )

    sensor = SensorIdField(required=False)
    asset = GenericAssetIdField(required=False)

    @validates_schema
    def validate_exactly_one_reference(self, data: dict, **kwargs):
        has_sensor = "sensor" in data
        has_asset = "asset" in data
        if has_sensor == has_asset:  # both or neither
            raise ValidationError(
                "The `group` field must reference exactly one of 'sensor' or 'asset'."
            )


class ShareField(fields.Field):
    """A share of a whole, above 0% and at most 100%, written as a fraction ("1/3"), a percentage ("33.3%") or a number (0.333).

    Deserializes to an exact ``Fraction``, and serializes to text that loads as the same share.
    """

    def __init__(self, *args, **kwargs):
        metadata = dict(kwargs.pop("metadata", {}))
        metadata.setdefault("oneOf", [{"type": "string"}, {"type": "number"}])
        super().__init__(*args, metadata=metadata, **kwargs)

    def _deserialize(self, value: Any, attr, data, **kwargs) -> Fraction:
        try:
            return parse_share(value)
        except ValueError as error:
            raise ValidationError(
                f"{error} Give a fraction such as '1/3', a percentage such as '50%', or a number above 0 and at most 1."
            ) from error

    def _serialize(self, value: Any, attr, obj, **kwargs) -> str | None:
        return None if value is None else str(value)


class GroupMembershipSchema(GroupReferenceSchema):
    """A device's membership of a group: the group's reference, with the share of the device's power that counts towards the group.

    The share is that of the device's own power that flows through the group's equipment.
    For example, a three-phase device behind a connection whose phases are groups belongs to each of them for a share of "1/3",
    and a single-phase device belongs to one of them, in full.
    """

    class Meta:
        description = "Membership of a group of devices whose aggregate power is constrained, with the share of the device's power that counts towards the group."

    share = ShareField(
        required=False,
        metadata=dict(
            description="The share of the device's power that counts towards the group, as a fraction, a percentage or a number. Defaults to 100%.",
            example="1/3",
        ),
    )


class GroupMembershipField(fields.Field):
    """The group a device belongs to, or a list of them for a device that belongs to several (see :class:`GroupMembershipSchema`).

    One group deserializes to a dict, and a list of groups to a list of dicts.
    """

    def __init__(self, *args, **kwargs):
        metadata = dict(kwargs.pop("metadata", {}))
        reference = {"$ref": "#/components/schemas/GroupMembership"}
        metadata.setdefault(
            "oneOf", [reference, {"type": "array", "items": reference, "minItems": 1}]
        )
        super().__init__(*args, metadata=metadata, **kwargs)
        self.membership_schema = GroupMembershipSchema()

    def _load(self, value: Any) -> dict:
        try:
            return self.membership_schema.load(value)
        except ValidationError as error:
            # Pass on the messages only: marshmallow would keep the fields that did load as this field's value.
            raise ValidationError(error.messages) from error

    def _deserialize(self, value: Any, attr, data, **kwargs) -> dict | list[dict]:
        if not isinstance(value, list):
            return self._load(value)
        if not value:
            raise ValidationError(
                "The `group` field lists no groups. Name at least one, or leave out the field."
            )
        groups, errors = [], {}
        for index, item in enumerate(value):
            try:
                groups.append(self._load(item))
            except ValidationError as error:
                errors[index] = error.messages
        if errors:
            raise ValidationError(errors)
        seen = set()
        for group in groups:
            kind = "sensor" if "sensor" in group else "asset"
            key = (kind, group[kind].id)
            if key in seen:
                raise ValidationError(
                    f"The `group` field lists {kind} {key[1]} more than once. Name each group once, with the total share."
                )
            seen.add(key)
        return groups

    def _serialize(self, value: Any, attr, obj, **kwargs) -> dict | list[dict] | None:
        if value is None:
            return None
        return self.membership_schema.dump(value, many=isinstance(value, list))
