from __future__ import annotations

from typing import Any
import json

from marshmallow import fields, ValidationError


class JSON(fields.Field):
    def _deserialize(self, value, attr, data, **kwargs):
        # Accept already-deserialized JSON values from request parsers.
        if isinstance(value, (dict, list, int, float, bool)) or value is None:
            return value

        # Backward-compatible path: allow JSON-encoded strings.
        if isinstance(value, (str, bytes, bytearray)):
            try:
                return json.loads(value)
            except ValueError:
                raise ValidationError("Not a valid JSON string.")

        raise ValidationError("Not a valid JSON value.")

    def _serialize(self, value, attr, obj, **kwargs) -> str:
        return json.dumps(value)


# What a sensor's values are (the sensor attribute ``quantity-type``), which says how they are resampled and converted:
# - a flow, such as power in kW: repeated when upsampled, averaged when downsampled;
# - a stock change, such as energy per interval in kWh: split when upsampled, summed when downsampled;
# - a stock (a level), such as a state of charge in kWh: repeated when upsampled, averaged when downsampled,
#   and never converted from a flow.
QUANTITY_TYPES = ("flow", "stock-change", "stock")
# How a sensor's values are aggregated when downsampled (the sensor attribute ``resampling-method``),
# overriding what its quantity type implies; when upsampled, ``sum`` splits values and anything else repeats them.
RESAMPLING_METHODS = ("mean", "sum", "min", "max", "first", "last")


def _get_attribute(sensor, key: str):
    get_attribute = getattr(sensor, "get_attribute", None)
    return get_attribute(key) if get_attribute is not None else None


def get_quantity_type(sensor) -> str | None:
    """The sensor's quantity type (see ``QUANTITY_TYPES``), or None if it does not say."""
    return _get_attribute(sensor, "quantity-type")


def get_resampling_method(sensor) -> str | None:
    """The sensor's resampling method (see ``RESAMPLING_METHODS``), or None if it does not say."""
    return _get_attribute(sensor, "resampling-method")


def validate_special_attributes(key: str, value: Any):
    """Validate attributes with a special meaning in FlexMeasures."""
    if key == "quantity-type" and value not in QUANTITY_TYPES:
        raise ValidationError(
            f"Unknown quantity-type '{value}': use one of {', '.join(QUANTITY_TYPES)}."
        )
    if key == "resampling-method" and value not in RESAMPLING_METHODS:
        raise ValidationError(
            f"Unknown resampling-method '{value}': use one of {', '.join(RESAMPLING_METHODS)}."
        )
    if key == "interpolate":
        # Deferred, because altair is only needed here,
        # so we keep it out of FlexMeasures' eager app-boot import chain.
        from altair.vegalite.schema import Interpolate

        Interpolate.validate(value)
