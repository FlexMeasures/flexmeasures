from __future__ import annotations

from datetime import timedelta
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


class JSONObject(JSON):
    """A JSON object (a dict), such as attributes, which are stored as a dict in a JSONB column.

    Like ``JSON``, it also accepts a JSON-encoded string, for backward compatibility.
    """

    def _deserialize(self, value, attr, data, **kwargs) -> dict:
        value = super()._deserialize(value, attr, data, **kwargs)
        if not isinstance(value, dict):
            raise ValidationError(
                f'Must be a JSON object, such as {{"key": "value"}}, not {_describe_json_type(value)}.'
            )
        return value


def _describe_json_type(value) -> str:
    """Name the JSON type of a deserialized value, for an error message, such as "a list"."""
    if isinstance(value, bool):
        return "a boolean"
    if isinstance(value, (int, float)):
        return "a number"
    if isinstance(value, str):
        return "a string"
    if isinstance(value, list):
        return "a list"
    return "null"


# How each of a sensor's values relates to its interval (the sensor attribute ``cell-method``),
# following the cell methods of the CF Conventions (section 7.3, with the method names in Appendix E), such as ``time: sum``:
# https://cfconventions.org/Data/cf-conventions/cf-conventions-1.11/cf-conventions.html#cell-methods
# - ``sum``: a change over the interval, such as a meter's kWh per quarter-hour: split when upsampled, summed when downsampled;
# - ``mean``: a level or a flow, such as state-of-charge targets in kWh or power in kW: repeated and averaged;
# - ``maximum`` and ``minimum``: bounds over the interval;
# - ``point``: an instant, which only a sensor with a resolution of zero can record.
CELL_METHODS = ("sum", "mean", "maximum", "minimum", "point")


def get_cell_method(sensor) -> str | None:
    """The sensor's cell method (see ``CELL_METHODS``), or None if it does not say.

    :raises ValidationError: if the sensor's ``cell-method`` attribute has an unknown value, so a typo is not mistaken for the default
    """
    get_attribute = getattr(sensor, "get_attribute", None)
    cell_method = get_attribute("cell-method") if get_attribute is not None else None
    if cell_method is not None and cell_method not in CELL_METHODS:
        raise ValidationError(
            f"Sensor {getattr(sensor, 'id', '')} has an unknown value for its attribute 'cell-method' ('{cell_method}'):"
            f" use one of {', '.join(CELL_METHODS)}."
        )
    return cell_method


# Sensor attributes with a special meaning whose names are kebab-case, so a snake_case (or otherwise cased) spelling is refused.
KEBAB_CASE_SPECIAL_ATTRIBUTES = ("cell-method",)


def validate_cell_method_fits_resolution(attributes: dict | None, event_resolution):
    """Refuse ``cell-method: point`` on a sensor whose resolution is not zero.

    An instant has no duration, so the moment of each value would be unclear (the start of the event, its end or some time in between).
    Sensors that already combine the two (which was possible before v1.3.0) keep working, so only call this when either one is set or changed.

    :raises ValidationError: if the attributes and the resolution contradict each other
    """
    cell_method = (attributes or {}).get("cell-method")
    if cell_method == "point" and event_resolution != timedelta(0):
        raise ValidationError(
            "'cell-method: point' says that each value stands for an instant, so it needs a sensor with a resolution of zero (`PT0M`)."
            " If each value stands for the whole event, use another 'cell-method', such as 'mean'."
        )


def validate_special_attributes(key: str, value: Any):
    """Validate attributes with a special meaning in FlexMeasures."""
    for special in KEBAB_CASE_SPECIAL_ATTRIBUTES:
        if key != special and key.replace("_", "-").lower() == special:
            raise ValidationError(
                f"Unknown attribute '{key}': did you mean '{special}'? Attributes with a special meaning would otherwise be ignored."
            )
    if key == "cell-method" and value not in CELL_METHODS:
        raise ValidationError(
            f"Unknown value for 'cell-method' ('{value}'): use one of {', '.join(CELL_METHODS)}."
        )
    if key == "interpolate":
        # Deferred, because altair is only needed here,
        # so we keep it out of FlexMeasures' eager app-boot import chain.
        from altair.vegalite.schema import Interpolate
        from jsonschema import ValidationError as JSONSchemaValidationError

        try:
            Interpolate.validate(value)
        except JSONSchemaValidationError as e:
            raise ValidationError(
                f"Unknown value for 'interpolate' ('{value}'): use one of {', '.join(e.validator_value)}."
            )
