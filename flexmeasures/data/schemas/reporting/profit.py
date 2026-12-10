from marshmallow import (
    fields,
    ValidationError,
    validates_schema,
    validate,
    post_load,
    validates,
)

from flexmeasures.data.schemas.reporting import (
    ReporterConfigSchema,
    ReporterParametersSchema,
)

from flexmeasures.data.schemas.io import Input
from flexmeasures.data.schemas.sensors import SensorIdOrReferenceField
from flexmeasures.data.schemas.utils import SupportsLegacyFieldAliases
from flexmeasures.utils.unit_utils import is_currency_unit

# The fields of a sensor reference that the price references of the ProfitOrLossReporter take, by their attribute names.
# Besides the sensor, these are the source filters of a sensor reference (see `SENSOR_REFERENCE_SOURCE_FILTER_KEYS`).
PRICE_REFERENCE_FIELDS = (
    "sensor",
    "source_types",
    "exclude_source_types",
    "sources",
    "source_account",
)


class ProfitOrLossReporterConfigSchema(
    SupportsLegacyFieldAliases, ReporterConfigSchema
):
    """Schema for the ProfitOrLossReporter configuration

    Each price is a sensor reference, such as `{"sensor": 2}`. A bare sensor ID is still accepted, and is dumped as a reference.
    The reference can say which of the sensor's data to use, with the source filters of a sensor reference:
    `source-types`, `exclude-source-types`, `sources` and `source-account`.

    Multiword fields are spelled in kebab-case, such as `consumption-price`.
    The spellings the fields had before are still accepted, but a field given in two spellings is refused:
    `consumption_price_sensor` and `production_price_sensor`, which were the only spellings up to v1.1,
    `consumption-price-sensor` and `production-price-sensor`, and `loss_is_positive`.

    Example:
    .. code-block:: json
        {
            "production-price" : {"sensor": 1},
            "consumption-price" : {"sensor": 2, "exclude-source-types": ["forecaster"]},
            "loss-is-positive" : true
        }
    """

    refuse_both_spellings = True
    legacy_field_aliases = {
        "consumption_price_sensor": "consumption-price",
        "consumption-price-sensor": "consumption-price",
        "production_price_sensor": "production-price",
        "production-price-sensor": "production-price",
        "loss_is_positive": "loss-is-positive",
    }

    # These load as a SensorReference; the attributes keep their names, for code passing a deserialized config.
    consumption_price_sensor = SensorIdOrReferenceField(
        required=False,
        data_key="consumption-price",
        reference_fields=PRICE_REFERENCE_FIELDS,
        always_reference=True,
    )
    production_price_sensor = SensorIdOrReferenceField(
        required=False,
        data_key="production-price",
        reference_fields=PRICE_REFERENCE_FIELDS,
        always_reference=True,
    )

    # set this to True to get the losses as positive values, otherwise, profit is positive.
    loss_is_positive = fields.Bool(
        load_default=False,
        dump_default=True,
        required=False,
        data_key="loss-is-positive",
    )

    @validates_schema
    def validate_price_sensors(self, data, **kwargs):
        """check that at least one of the two prices is given"""
        if (
            "consumption_price_sensor" not in data
            and "production_price_sensor" not in data
        ):
            raise ValidationError(
                "At least one of the two prices, `consumption-price` or `production-price`, is required."
            )

    @post_load
    def complete_price_sensors(self, data, **kwargs):

        if "consumption_price_sensor" not in data:
            data["consumption_price_sensor"] = data["production_price_sensor"]
        if "production_price_sensor" not in data:
            data["production_price_sensor"] = data["consumption_price_sensor"]

        return data

    @validates("consumption_price_sensor")
    def validate_consumption_price_units(self, value, **kwargs):
        if not value.sensor.measures_energy_price:
            raise ValidationError(
                f"`consumption-price` has wrong units. Expected `Energy / Currency` but got `{value.unit}`"
            )

    @validates("production_price_sensor")
    def validate_production_price_units(self, value, **kwargs):
        if not value.sensor.measures_energy_price:
            raise ValidationError(
                f"`production-price` has wrong units. Expected `Energy / Currency` but got `{value.unit}`"
            )


class ProfitOrLossReporterParametersSchema(ReporterParametersSchema):
    """Schema for the ProfitOrLossReporter parameters

    Example:
    .. code-block:: json
        {
            "input": [
                {
                    "sensor": 1
                }
            ],
            "output": [
                {
                    "sensor": 2
                }
            ],
            "start" : "2023-01-01T00:00:00+00:00",
            "end" : "2023-01-03T00:00:00+00:00"
        }
    """

    # redefining input to restrict the input length to 1
    input = fields.List(
        fields.Nested(Input()),
        required=True,
        validate=validate.Length(min=1, max=1),
    )

    @validates("input")
    def validate_input_measures_power_energy(self, value, **kwargs):
        if not (
            value[0]["sensor"].measures_power or value[0]["sensor"].measures_energy
        ):
            raise ValidationError(
                "Input sensor can only contain power or energy values."
            )

    @validates("output")
    def validate_output_unit_currency(self, value, **kwargs):
        for output_description in value:
            if not is_currency_unit(output_description["sensor"].unit):
                raise ValidationError(
                    "Output sensor unit can only be a currency, e.g. EUR."
                )
