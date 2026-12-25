from __future__ import annotations

from collections import OrderedDict
from datetime import timedelta
from typing import Any, Callable, Dict

from flask import current_app

from marshmallow import (
    Schema,
    fields,
    validate,
    validates,
    validates_schema,
    ValidationError,
    pre_load,
    post_dump,
    post_load,
)

from flexmeasures.data.models.time_series import Sensor

from flexmeasures.data.schemas.generic_assets import GenericAssetIdField
from flexmeasures.data.schemas.scheduling.config import (  # noqa: F401
    SchedulerConfigSchema,
    find_momentary_flex_config_fields,
    strip_momentary_flex_fields,
)
from flexmeasures.data.schemas.sensors import (
    VariableQuantityField,
    SensorIdField,
    SensorReference,
    InflexibleDeviceSchema,
    OutputSensorReferenceSchema,
    PriceField,
)
from flexmeasures.data.schemas.scheduling import metadata
from flexmeasures.data.schemas.scheduling.groups import GroupReferenceSchema
from flexmeasures.data.schemas.units import UnitField
from flexmeasures.utils.doc_utils import rst_to_openapi
from flexmeasures.data.schemas.times import (
    AwareDateTimeField,
    DurationField,
    PlanningDurationField,
    ResolutionField,
)
from flexmeasures.data.schemas.utils import FMValidationError
from flexmeasures.utils.flexmeasures_inflection import indefinite_article
from flexmeasures.utils.unit_utils import (
    ur,
    units_are_convertible,
    is_capacity_price_unit,
    is_energy_price_unit,
    is_power_unit,
    is_currency_unit,
    is_energy_unit,
)
from flexmeasures.utils.validation_utils import validate_variable_quantity

# The breach price (per kWh, in the flex-context's currency) that softens SoC constraints when relaxation is asked for, unless a breach price is set explicitly.
DEFAULT_SOC_BREACH_PRICE_PER_KWH = 1000


class NoTimeSeriesSpecs(Schema):

    @validates_schema
    def forbid_time_series_specs(self, data: dict, **kwargs):
        """Do not allow time series specs for the flex-context fields saved in the db."""

        # List of keys to check for time series specs
        keys_to_check = []
        # All the keys in this list are all fields of type VariableQuantity
        for field_var, field in self.declared_fields.items():
            if isinstance(field, VariableQuantityField):
                keys_to_check.append((field_var, field))

        # Check each key and raise a ValidationError if it's a list
        for field_var, field in keys_to_check:
            if field_var in data and isinstance(data[field_var], list):
                raise ValidationError(
                    "A time series specification (listing segments) is not supported when storing flex-context fields. Use a fixed quantity or a sensor reference instead.",
                    field_name=field.data_key,
                )


class CommitmentSchema(Schema):
    name = fields.Str(required=True, data_key="name", validate=validate.Length(min=1))
    # Optional scoping: bind this commitment to the aggregate flow of a subset of devices,
    # rather than binding each device of the commodity separately.
    # Give either a list of power `sensors` (a cherry-pick that may span electrical groups,
    # e.g. an aFRR band on a site's e-heaters),
    # or a `group` reference (the members of an electrical group); at most one of the two.
    # Either scope includes a device whether flexible or inflexible,
    # so listing a group's member sensors resolves to the same set as scoping by that group.
    # The commitment binds the net signed aggregate of the scoped devices (consumption positive, production negative),
    # so consumers add, producers subtract,
    # and any inflexible (fixed) member contributes its fixed signed power (see StorageScheduler._resolve_commitment_scope).
    sensors = fields.List(
        SensorIdField(),
        required=False,
        data_key="sensors",
    )
    group = fields.Nested(
        GroupReferenceSchema,
        required=False,
        data_key="group",
    )
    # Not described in UI_FLEX_CONTEXT_SCHEMA or the Sphinx docs (it does show up
    # in the generated OpenAPI schema, without being promoted in field descriptions).
    # Internal bookkeeping only: not the documented way to associate a commitment
    # with a commodity. API users should instead place the commitment under the
    # relevant entry of the multi-commodity `commodities` list (one flex-context
    # per commodity) -- see StorageScheduler.convert_to_commitments, which matches
    # this field against each device's own `commodity`, defaulting to
    # "electricity" as well.
    commodity = fields.Str(
        required=False,
        load_default="electricity",
        data_key="commodity",
    )
    baseline = VariableQuantityField(
        "MW",
        required=True,
        data_key="baseline",
        error_messages={"required": "A commitment requires a baseline."},
    )
    up_price = PriceField("/MW", required=False, data_key="up-price")
    down_price = PriceField(
        "/MW",
        required=False,
        data_key="down-price",
    )

    @validates_schema
    def forbid_scope_conflict(self, commitment, **kwargs):
        """A commitment's scope is a sensor list or a group reference, not both."""
        if "sensors" in commitment and "group" in commitment:
            raise ValidationError(
                "A commitment may be scoped by 'sensors' or by 'group', not both.",
                field_name="sensors",
            )

    @validates_schema
    def require_a_price(self, commitment, **kwargs):
        """A commitment is worthless without at least one deviation price.

        The baseline requirement is enforced at the field level (required=True),
        so it also shows up in the generated OpenAPI schema; the either/or price
        requirement cannot be expressed per field.
        """
        if "up_price" not in commitment and "down_price" not in commitment:
            raise ValidationError(
                "A commitment requires at least one deviation price (up-price and/or down-price).",
                field_name="up-price",
            )

    @validates_schema
    def check_units(self, commitment, **kwargs):
        baseline_field = self.declared_fields["baseline"]
        if "baseline" in commitment:
            baseline_unit = baseline_field._get_unit(commitment["baseline"])
        else:
            baseline_unit = "MW"
        if is_power_unit(baseline_unit):
            price_validators = [
                is_capacity_price_unit,
                is_energy_price_unit,
            ]  # one of these must pass
            allowed_price_units = ["power", "energy"]
        # todo: consider supporting more types of baselines here later
        # elif is_energy_unit(baseline_unit):
        #     baseline_validator = is_energy_unit
        #     price_validators = [is_energy_price_unit]
        #     unit_type = "energy"
        else:
            raise ValidationError(
                "Commitment baseline must have a power unit.",
                field_name="baseline",
            )

        def _ensure_variable_quantity_passes_one_validator(
            variable_quantity: ur.Quantity | Sensor | dict,
            validators: list[Callable],
            field_name: str,
            error_message: str,
        ):
            if not any(
                [
                    validate_variable_quantity(
                        variable_quantity=variable_quantity,
                        unit_validator=validator,
                        data_key=field_name,
                    )
                    for validator in validators
                ]
            ):
                raise ValidationError(
                    message=error_message,
                    field_name=field_name,
                )

        if "up_price" in commitment:
            _ensure_variable_quantity_passes_one_validator(
                variable_quantity=commitment["up_price"],
                validators=price_validators,
                field_name="up-price",
                error_message=f"Commitment up-price must have a {' or '.join(allowed_price_units)} unit in its denominator.",
            )
        if "down_price" in commitment:
            _ensure_variable_quantity_passes_one_validator(
                variable_quantity=commitment["down_price"],
                validators=price_validators,
                field_name="down-price",
                error_message=f"Commitment down-price must have a {' or '.join(allowed_price_units)} unit in its denominator.",
            )


class DBCommitmentSchema(CommitmentSchema, NoTimeSeriesSpecs):
    pass


class PrioritySchema(Schema):
    """Breach prices for the devices that name this priority in their flex-model.

    Each breach price left out falls back to the one that applies in the context listing this priority.
    """

    priority = fields.Str(
        required=True,
        data_key="priority",
        metadata=dict(
            description="Name of the priority, as referred to by the flex-model's ``priority`` field."
        ),
    )
    soc_minima_breach_price = PriceField(
        "/MWh",
        data_key="soc-minima-breach-price",
        required=False,
        value_validator=validate.Range(min=0),
        metadata=metadata.SOC_MINIMA_BREACH_PRICE.to_dict(),
    )
    soc_maxima_breach_price = PriceField(
        "/MWh",
        data_key="soc-maxima-breach-price",
        required=False,
        value_validator=validate.Range(min=0),
        metadata=metadata.SOC_MAXIMA_BREACH_PRICE.to_dict(),
    )

    @validates("priority")
    def validate_priority_name(self, priority: str, **kwargs):
        """Reject blank names, which would be easy to mistype and hard to spot."""
        if not priority.strip():
            raise ValidationError("A priority needs a non-empty name.")

    @validates_schema
    def validate_sets_a_price(self, data: dict, **kwargs):
        """An entry without any breach price would change nothing, which is probably a mistake."""
        if not any(
            data.get(field) is not None
            for field in ("soc_minima_breach_price", "soc_maxima_breach_price")
        ):
            raise ValidationError(
                f"Priority '{data.get('priority')}' sets no breach price. Set its `soc-minima-breach-price` and/or `soc-maxima-breach-price`."
            )


class DBPrioritySchema(PrioritySchema, NoTimeSeriesSpecs):
    @validates_schema
    def validate_price_units(self, data: dict, **kwargs):
        """Check that each breach price, including one given as a sensor, is an energy price."""
        for field_name, field in self.declared_fields.items():
            if not isinstance(field, PriceField) or data.get(field_name) is None:
                continue
            value = data[field_name]
            if isinstance(value, ur.Quantity):
                unit = str(value.units)
            elif isinstance(value, (Sensor, SensorReference)):
                unit = value.unit
            else:
                # Time series specs are rejected by NoTimeSeriesSpecs.
                continue
            if not is_energy_price_unit(unit):
                raise ValidationError(
                    f"Energy price field '{field.data_key}' of priority '{data.get('priority')}' must have an energy price unit.",
                    field_name=field.data_key,
                )


class SharedSchema(Schema):
    """Shared schema for fields common across commodities in flex-context and commodity-context."""

    consumption_price = PriceField(
        "/MWh",
        required=False,
        data_key="consumption-price",
        return_magnitude=False,
        metadata=metadata.CONSUMPTION_PRICE.to_dict(),
    )

    production_price = PriceField(
        "/MWh",
        required=False,
        data_key="production-price",
        return_magnitude=False,
        metadata=metadata.PRODUCTION_PRICE.to_dict(),
    )

    ems_power_capacity_in_mw = VariableQuantityField(
        "MW",
        required=False,
        data_key="site-power-capacity",
        value_validator=validate.Range(min=0),
        metadata=metadata.SITE_POWER_CAPACITY.to_dict(),
    )

    ems_consumption_capacity_in_mw = VariableQuantityField(
        "MW",
        required=False,
        data_key="site-consumption-capacity",
        value_validator=validate.Range(min=0),
        metadata=metadata.SITE_CONSUMPTION_CAPACITY.to_dict(),
    )

    ems_production_capacity_in_mw = VariableQuantityField(
        "MW",
        required=False,
        data_key="site-production-capacity",
        value_validator=validate.Range(min=0),
        metadata=metadata.SITE_PRODUCTION_CAPACITY.to_dict(),
    )

    ems_consumption_breach_price = PriceField(
        "/MW",
        data_key="site-consumption-breach-price",
        required=False,
        value_validator=validate.Range(min=0),
        metadata=metadata.SITE_CONSUMPTION_BREACH_PRICE.to_dict(),
    )

    ems_production_breach_price = PriceField(
        "/MW",
        data_key="site-production-breach-price",
        required=False,
        value_validator=validate.Range(min=0),
        metadata=metadata.SITE_PRODUCTION_BREACH_PRICE.to_dict(),
    )

    ems_peak_consumption_in_mw = VariableQuantityField(
        "MW",
        required=False,
        data_key="site-peak-consumption",
        value_validator=validate.Range(min=0),
        load_default=ur.Quantity("0 kW"),
        metadata=metadata.SITE_PEAK_CONSUMPTION.to_dict(),
    )

    ems_peak_consumption_price = PriceField(
        "/MW",
        data_key="site-peak-consumption-price",
        required=False,
        value_validator=validate.Range(min=0),
        metadata=metadata.SITE_PEAK_CONSUMPTION_PRICE.to_dict(),
    )

    ems_peak_production_in_mw = VariableQuantityField(
        "MW",
        required=False,
        data_key="site-peak-production",
        value_validator=validate.Range(min=0),
        load_default=ur.Quantity("0 kW"),
        metadata=metadata.SITE_PEAK_PRODUCTION.to_dict(),
    )

    ems_peak_production_price = PriceField(
        "/MW",
        data_key="site-peak-production-price",
        required=False,
        value_validator=validate.Range(min=0),
        metadata=metadata.SITE_PEAK_PRODUCTION_PRICE.to_dict(),
    )

    # Breach prices for device capacity constraints
    consumption_breach_price = PriceField(
        "/MW",
        data_key="consumption-breach-price",
        required=False,
        value_validator=validate.Range(min=0),
        metadata=metadata.CONSUMPTION_BREACH_PRICE.to_dict(),
    )
    production_breach_price = PriceField(
        "/MW",
        data_key="production-breach-price",
        required=False,
        value_validator=validate.Range(min=0),
        metadata=metadata.PRODUCTION_BREACH_PRICE.to_dict(),
    )
    soc_minima_breach_price = PriceField(
        "/MWh",
        data_key="soc-minima-breach-price",
        required=False,
        value_validator=validate.Range(min=0),
        metadata=metadata.SOC_MINIMA_BREACH_PRICE.to_dict(),
    )
    soc_maxima_breach_price = PriceField(
        "/MWh",
        data_key="soc-maxima-breach-price",
        required=False,
        value_validator=validate.Range(min=0),
        metadata=metadata.SOC_MAXIMA_BREACH_PRICE.to_dict(),
    )
    soc_delta_breach_price = PriceField(
        "/MWh",
        data_key="soc-delta-breach-price",
        required=False,
        value_validator=validate.Range(min=0),
        metadata=metadata.SOC_DELTA_BREACH_PRICE.to_dict(),
    )
    priorities = fields.Nested(
        PrioritySchema,
        data_key="priorities",
        required=False,
        many=True,
        metadata=metadata.PRIORITIES.to_dict(),
    )

    @validates("priorities")
    def validate_priorities_unique(self, priorities: list[dict], **kwargs):
        """Validate that each priority is listed at most once, so a device's breach prices are unambiguous."""
        names = [
            priority["priority"] for priority in priorities if "priority" in priority
        ]
        duplicates = {name for name in names if names.count(name) > 1}
        if duplicates:
            raise ValidationError(
                f"Each priority may only be listed once in `priorities`. Duplicate(s): {sorted(duplicates)}."
            )

    # Relaxation fields
    relax_constraints = fields.Bool(
        data_key="relax-constraints",
        load_default=True,
        metadata=metadata.RELAX_CONSTRAINTS.to_dict(),
    )
    # The None default means "not set", in which case the umbrella relax-constraints flag decides (see relaxation_asked_for).
    relax_soc_constraints = fields.Bool(
        data_key="relax-soc-constraints",
        load_default=None,
        metadata=metadata.RELAX_SOC_CONSTRAINTS.to_dict(),
    )
    relax_capacity_constraints = fields.Bool(
        data_key="relax-capacity-constraints",
        load_default=False,
        metadata=metadata.RELAX_CAPACITY_CONSTRAINTS.to_dict(),
    )
    # The None default means "not set", in which case the umbrella relax-constraints flag decides (see relaxation_asked_for).
    relax_site_capacity_constraints = fields.Bool(
        data_key="relax-site-capacity-constraints",
        load_default=None,
        metadata=metadata.RELAX_SITE_CAPACITY_CONSTRAINTS.to_dict(),
    )

    commitments = fields.Nested(
        CommitmentSchema,
        data_key="commitments",
        required=False,
        many=True,
        metadata=metadata.COMMITMENTS.to_dict(),
    )

    # todo: deprecated since flexmeasures==1.0
    inflexible_device_sensors = fields.List(
        SensorIdField(),
        data_key="inflexible-device-sensors",
        metadata=metadata.INFLEXIBLE_DEVICE_SENSORS.to_dict(),
    )

    inflexible_consumption = fields.List(
        fields.Nested(InflexibleDeviceSchema),
        data_key="inflexible-consumption",
        metadata=metadata.INFLEXIBLE_CONSUMPTION.to_dict(),
    )
    inflexible_production = fields.List(
        fields.Nested(InflexibleDeviceSchema),
        data_key="inflexible-production",
        metadata=metadata.INFLEXIBLE_PRODUCTION.to_dict(),
    )

    # Aggregate output sensors
    aggregate_consumption = fields.Nested(
        OutputSensorReferenceSchema,
        required=False,
        data_key="aggregate-consumption",
        metadata=metadata.AGGREGATE_CONSUMPTION.to_dict(),
    )
    aggregate_production = fields.Nested(
        OutputSensorReferenceSchema,
        required=False,
        data_key="aggregate-production",
        metadata=metadata.AGGREGATE_PRODUCTION.to_dict(),
    )

    @validates_schema
    def check_inflexible_devices(self, data: dict, **kwargs):
        """Check assumptions about inflexible devices.

        1. The deprecated ``inflexible-device-sensors`` field must not be mixed with
           ``inflexible-consumption``/``inflexible-production``.
        2. Each sensor may be listed at most once across the two new fields.
        3. A sensor's explicit ``consumption_is_positive`` attribute must not contradict
           the sign convention of the field it is listed under. Note the deliberate
           asymmetry with the legacy read path: here only the sensor's own explicitly
           set attribute counts (as in the flex-model's consumption/production output
           sensors), whereas ``inflexible-device-sensors`` entries defer to
           ``Sensor.get_attribute`` (which falls back to the sensor's asset).
        """
        if "inflexible_device_sensors" in data and (
            "inflexible_consumption" in data or "inflexible_production" in data
        ):
            raise ValidationError(
                "Must pass either inflexible-device-sensors (deprecated) or inflexible-consumption/inflexible-production.",
                field_name="inflexible-device-sensors",
            )

        seen_sensor_ids = set()
        for field, data_key, consumption_is_positive in (
            ("inflexible_consumption", "inflexible-consumption", True),
            ("inflexible_production", "inflexible-production", False),
        ):
            for entry in data.get(field, []):
                sensor = entry.sensor if isinstance(entry, SensorReference) else entry
                if sensor.id in seen_sensor_ids:
                    raise ValidationError(
                        f"Sensor {sensor.id} may only be listed once across inflexible-consumption and inflexible-production.",
                        field_name=data_key,
                    )
                seen_sensor_ids.add(sensor.id)
                explicit_attribute = (sensor.attributes or {}).get(
                    "consumption_is_positive"
                )
                if (
                    explicit_attribute is not None
                    and explicit_attribute != consumption_is_positive
                ):
                    raise ValidationError(
                        f"Sensor {sensor.id} has `consumption_is_positive={explicit_attribute}`, which conflicts with the sign convention of the `{data_key}` field.",
                        field_name=data_key,
                    )

    @staticmethod
    def relaxation_asked_for(data: dict, specific_field: str) -> bool:
        """Resolve a specific relax flag, falling back to the umbrella flag when the specific flag is not set.

        An explicitly set specific flag (e.g. ``relax-soc-constraints``) takes precedence;
        otherwise, the umbrella ``relax-constraints`` flag (which defaults to True) decides.

        :param data:            The deserialized (snake_case) flex-context data.
        :param specific_field:  Name of the specific relax flag to resolve, e.g. "relax_soc_constraints".
        :returns:               Whether the given kind of constraint relaxation is asked for.
        """
        specific = data.get(specific_field)
        if specific is None:
            return bool(data.get("relax_constraints", True))
        return specific

    def set_default_breach_prices(
        self, data: dict, fields: list[str], price: ur.Quantity
    ):
        """Fill in default breach prices, for fields without an explicitly set price.

        This relies on _try_to_convert_price_units to run first, setting a shared currency unit.
        """
        for field in fields:
            if data.get(field) is not None:
                # An explicitly set breach price is never overwritten.
                continue
            # use the same denominator as defined in the field
            data[field] = price.to(
                data["shared_currency_unit"]
                + "/"
                + self.declared_fields[field].to_unit.split("/")[-1]
            )
        return data

    def set_default_breach_prices_where_relaxed(self, data: dict) -> dict:
        """Fill in the default breach prices of the constraints that the context asks to relax.

        Each context (the top level of a flex-context, or a commodity context) relaxes its constraints on its own terms,
        so a commodity context gets these defaults, too.
        Breach prices set explicitly are never overwritten.

        :param data:    The deserialized (snake_case) context, with its shared currency unit set.
        :returns:       The same context, for convenience.
        """
        shared_currency = ur.Quantity(data["shared_currency_unit"])

        # Fill in default soc breach prices when asked to relax SoC constraints, for any breach price not already set explicitly.
        # An explicit relax-soc-constraints takes precedence and otherwise the umbrella relax-constraints (which defaults to True) decides:
        # setting either flag to False keeps SoC minima/maxima as hard constraints.
        if self.relaxation_asked_for(data, "relax_soc_constraints"):
            self.set_default_breach_prices(
                data,
                fields=["soc_minima_breach_price", "soc_maxima_breach_price"],
                price=DEFAULT_SOC_BREACH_PRICE_PER_KWH
                * shared_currency
                / ur.Quantity("kWh"),
            )
            # Leaving forecast soc-usage or soc-gain unapplied is a last resort,
            # so its default sits well above the default SoC breach price.
            # A SoC breach is also priced per hour of breach (1000 per kWh per hour),
            # so at 50000 per kWh, leaving the forecast out only wins over a breach lasting more than about two days.
            self.set_default_breach_prices(
                data,
                fields=["soc_delta_breach_price"],
                price=50000 * shared_currency / ur.Quantity("kWh"),
            )

        # Fill in default capacity breach prices when asked to relax capacity constraints, unless the caller already priced a breach themselves.
        # Note that the blanket 'relax-constraints' does not cover device capacities.
        # A directional capacity can state a physical impossibility (a heat pump that cannot produce),
        # rather than an economic limit, so softening it has to name the thing being softened.
        # That leaves 'relax-capacity-constraints', or setting the device breach prices directly.
        # Unlike the SoC and site capacity pairs (which are relaxed by default and filled per field),
        # pricing one direction explicitly here puts the caller in charge of both directions,
        # rather than mixing their price with our default (see test_explicit_device_breach_price_is_not_overwritten).
        if (
            data.get("relax_capacity_constraints")
            and data.get("consumption_breach_price") is None
            and data.get("production_breach_price") is None
        ):
            self.set_default_breach_prices(
                data,
                fields=["consumption_breach_price", "production_breach_price"],
                price=100 * shared_currency / ur.Quantity("kW"),
            )

        # Fill in default site capacity breach prices when asked to relax site capacity constraints, for any breach price not already set explicitly.
        # An explicit relax-site-capacity-constraints takes precedence and otherwise the umbrella relax-constraints (which defaults to True) decides:
        # setting either flag to False keeps the site capacities as hard constraints.
        if self.relaxation_asked_for(data, "relax_site_capacity_constraints"):
            self.set_default_breach_prices(
                data,
                fields=["ems_consumption_breach_price", "ems_production_breach_price"],
                price=10000 * shared_currency / ur.Quantity("kW"),
            )
        return data

    @validates_schema(pass_original=True)
    def _try_to_convert_price_units(self, data: dict, original_data: dict, **kwargs):
        """Convert price units to the same unit and scale if they can (incl. same currency)."""

        shared_currency_unit = None
        previous_field_name = None
        for field in self.declared_fields:
            if isinstance(self.declared_fields[field], PriceField) and field in data:
                price_field = self.declared_fields[field]
                price_unit = price_field._get_unit(data[field])
                currency_unit = str(
                    (
                        ur.Quantity(price_unit) / ur.Quantity(f"1{price_field.to_unit}")
                    ).units
                )

                if shared_currency_unit is None:
                    shared_currency_unit = str(
                        ur.Quantity(currency_unit).to_base_units().units
                    )
                    previous_field_name = price_field.data_key
                if not units_are_convertible(currency_unit, shared_currency_unit):
                    field_name = price_field.data_key
                    original_price_unit = price_field._get_original_unit(
                        original_data[field_name], data[field]
                    )
                    error_message = f"Invalid unit. A valid unit would be, for example, '{shared_currency_unit + price_field.to_unit}' (this example uses '{shared_currency_unit}', because '{previous_field_name}' used that currency). However, you passed an incompatible price ('{original_price_unit}') for the '{field_name}' field."
                    if shared_currency_unit not in price_unit:
                        error_message += f" Also note that all prices in the flex-context must share the same currency unit (in this case: '{shared_currency_unit}')."
                    raise ValidationError(error_message, field_name=field_name)
        # Also hold the nested commitment prices to the shared currency
        shared_currency_unit, previous_field_name = (
            self._validate_commitment_price_units(
                data, shared_currency_unit, previous_field_name
            )
        )
        # And the breach prices per priority
        shared_currency_unit, previous_field_name = self._validate_priority_price_units(
            data, shared_currency_unit, previous_field_name
        )

        if shared_currency_unit is not None:
            data["shared_currency_unit"] = shared_currency_unit
        elif sensor := data.get("consumption_price_sensor"):
            data["shared_currency_unit"] = self._to_currency_per_mwh(sensor.unit)
        elif sensor := data.get("production_price_sensor"):
            data["shared_currency_unit"] = self._to_currency_per_mwh(sensor.unit)
        else:
            # No user-given price fields at all: fall back to "EUR", but flag this
            # as a default (not user-given), so cross-context/cross-schema currency
            # comparisons can skip it (a price-free context should never trip a
            # currency-mismatch error against the rest of a differently-currencied
            # portfolio; see CommodityFlexContextSchema.fill_grid_connection_defaults
            # and FlexContextSchema.validate_commodity_contexts_shared_currency).
            data["shared_currency_unit"] = "EUR"
            data["shared_currency_unit_is_default"] = True
        return data

    def _validate_commitment_price_units(
        self,
        data: dict,
        shared_currency_unit: str | None,
        previous_field_name: str | None,
    ) -> tuple[str | None, str | None]:
        """Hold the nested commitment prices to the shared currency."""
        for commitment in data.get("commitments", []):
            for field, price_field in CommitmentSchema._declared_fields.items():
                if not isinstance(price_field, PriceField) or field not in commitment:
                    continue
                price_unit = price_field._get_unit(commitment[field])
                currency_unit = self._extract_currency_unit(price_unit)
                if shared_currency_unit is None:
                    shared_currency_unit = str(
                        ur.Quantity(currency_unit).to_base_units().units
                    )
                    previous_field_name = price_field.data_key
                if not units_are_convertible(currency_unit, shared_currency_unit):
                    field_name = price_field.data_key
                    error_message = f"Invalid unit. A valid unit would be, for example, '{shared_currency_unit}/MWh' (this example uses '{shared_currency_unit}', because '{previous_field_name}' used that currency). However, you passed an incompatible price ('{price_unit}') for the '{field_name}' field of commitment '{commitment.get('name')}'. Also note that all prices in the flex-context must share the same currency unit (in this case: '{shared_currency_unit}')."
                    raise ValidationError(error_message, field_name="commitments")
        return shared_currency_unit, previous_field_name

    def _validate_priority_price_units(
        self,
        data: dict,
        shared_currency_unit: str | None,
        previous_field_name: str | None,
    ) -> tuple[str | None, str | None]:
        """Hold the breach prices per priority to the shared currency."""
        for priority in data.get("priorities", []):
            for field, price_field in PrioritySchema._declared_fields.items():
                if not isinstance(price_field, PriceField) or field not in priority:
                    continue
                price_unit = price_field._get_unit(priority[field])
                # In base units, so that a price per kWh (e.g. from a sensor in EUR/kWh) gives the currency, too.
                currency_unit = str(
                    (ur.Quantity(price_unit) / ur.Quantity(f"1{price_field.to_unit}"))
                    .to_base_units()
                    .units
                )
                if not is_currency_unit(currency_unit):
                    raise ValidationError(
                        f"Invalid unit. A valid unit would be, for example, 'EUR{price_field.to_unit}'. However, you passed '{price_unit}' for the '{price_field.data_key}' field of priority '{priority.get('priority')}'.",
                        field_name="priorities",
                    )
                if shared_currency_unit is None:
                    shared_currency_unit = str(
                        ur.Quantity(currency_unit).to_base_units().units
                    )
                    previous_field_name = price_field.data_key
                if not units_are_convertible(currency_unit, shared_currency_unit):
                    field_name = price_field.data_key
                    error_message = f"Invalid unit. A valid unit would be, for example, '{shared_currency_unit}/MWh' (this example uses '{shared_currency_unit}', because '{previous_field_name}' used that currency). However, you passed an incompatible price ('{price_unit}') for the '{field_name}' field of priority '{priority.get('priority')}'. Also note that all prices in the flex-context must share the same currency unit (in this case: '{shared_currency_unit}')."
                    raise ValidationError(error_message, field_name="priorities")
        return shared_currency_unit, previous_field_name

    @staticmethod
    def _extract_currency_unit(price_unit: str) -> str:
        """Obtain the currency part of a price unit, whose denominator may vary.

        >>> FlexContextSchema()._extract_currency_unit("EUR/MWh")
        'EUR'
        >>> FlexContextSchema()._extract_currency_unit("USD/MW")
        'USD'
        """
        q = ur.Quantity(f"1 {price_unit}")
        for denominator in ("MWh", "MW"):
            candidate = str((q * ur.Quantity(f"1 {denominator}")).to_base_units().units)
            if is_currency_unit(candidate):
                return candidate
        return str(q.units)

    @classmethod
    def _currency_denominated_fields(cls) -> tuple[str, ...]:
        """Names of the schema's currency-denominated fields, selected by type (PriceField).

        These are the fields that CommodityFlexContextSchema's smart defaults
        (fill_grid_connection_defaults) may fill with a fallback "EUR" price/breach
        price when a context has no user-given price fields at all.

        >>> FlexContextSchema._currency_denominated_fields()[:2]
        ('consumption_price', 'production_price')
        """
        return tuple(
            name
            for name, field in cls._declared_fields.items()
            if isinstance(field, PriceField)
        )

    @classmethod
    def _rebase_default_context_currency(cls, context: dict, new_currency: str):
        """Re-express a price-free context's fallback-currency fields in another currency.

        Only called for a commodity context that had no user-given price fields
        (``shared_currency_unit_is_default`` is True), once a real portfolio
        currency becomes known (e.g. from the top-level flex-context, or from a
        sibling commodity context). All of that context's currency-denominated
        fields were filled with plain quantities in a fallback "EUR", so their
        magnitudes carry over unchanged under the new currency label (no FX
        conversion is implied or attempted).
        """
        for field in cls._currency_denominated_fields():
            value = context.get(field)
            if not isinstance(value, ur.Quantity):
                continue
            old_units = str(value.units)
            denominator = old_units.split("/", 1)[1] if "/" in old_units else None
            new_unit = (
                new_currency if denominator is None else f"{new_currency}/{denominator}"
            )
            context[field] = ur.Quantity(value.magnitude, new_unit)
        context["shared_currency_unit"] = new_currency
        context["shared_currency_unit_is_default"] = False

    @staticmethod
    def _to_currency_per_mwh(price_unit: str) -> str:
        """Convert a price unit to a base currency used to express that price per MWh.

        >>> FlexContextSchema()._to_currency_per_mwh("EUR/MWh")
        'EUR'
        >>> FlexContextSchema()._to_currency_per_mwh("EUR/kWh")
        'EUR'
        """
        currency = str(ur.Quantity(price_unit + " * MWh").to_base_units().units)
        return currency


class CommodityFlexContextSchema(SharedSchema):
    commodity = fields.Str(
        required=False,
        load_default="electricity",
        data_key="commodity",
        metadata=metadata.COMMODITY_FLEX_CONTEXT.to_dict(),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        commodity_field = self.fields.pop("commodity")
        self.fields = OrderedDict(
            [("commodity", commodity_field), *self.fields.items()]
        )

    @pre_load
    def forbid_deprecated_price_sensors(self, data: dict, **kwargs):
        """Reject the deprecated price sensor fields, which a commodity context does not support.

        Only a top-level flex-context still accepts `consumption-price-sensor` and `production-price-sensor`,
        for backwards compatibility, and only while the top level serves as the electricity context.
        Once an electricity context is listed, the top-level fields are folded into it (see merge_flex_contexts),
        so a deprecated price sensor at the top level, e.g. in the flex-context stored on an asset, is rejected here, too,
        rather than being left unused, which would price electricity at the smart-default price of zero.
        A commodity context takes `consumption-price` and `production-price` instead, which also accept a sensor.
        This is deliberately not documented for users, who should not be using the deprecated fields anyway.
        """
        for field, replacement in (
            ("consumption-price-sensor", "consumption-price"),
            ("production-price-sensor", "production-price"),
        ):
            if field in data:
                raise ValidationError(
                    f"A commodity context does not support the deprecated `{field}` field, which is what a top-level one becomes once the top-level fields are folded into an electricity context. "
                    f'Use `{replacement}` instead, e.g. `"{replacement}": {{"sensor": <id>}}`, also in the flex-context stored on the asset.',
                    field_name=field,
                )
        return data

    @post_load(pass_original=True)
    def fill_grid_connection_defaults(self, data: dict, original_data: dict, **kwargs):
        """Fill in smarter defaults for a commodity context's grid-connection fields.

        A commodity context (an entry of the top-level `commodities` list) may omit
        some or all of the grid-connection fields (`consumption-price`,
        `production-price`, `site-consumption-capacity`, `site-production-capacity`,
        `site-power-capacity`). Rather than leaving those simply unset (which, for
        `consumption-price`, would make the scheduler fail, since it requires one),
        we derive sensible defaults from *which* of those five fields were explicitly
        given (inspecting the original input, not post-default-fill presence).

        A price given for a direction (consumption or production) implies a grid
        connection in that direction, with an unlimited capacity unless a capacity
        is also given; a capacity given for a direction (without a price) implies a
        0 price in that direction; and anything not implied by a given field
        defaults to "no connection" (0 capacity, as a soft constraint). The
        exception is `site-power-capacity` given on its own, which sets a *hard*
        (symmetric) capacity limit instead. See :ref:`commodity_context_defaults`
        for the full user-facing explanation, including worked examples.

        Precedence (single-field triggers):

        1. None of the five given (e.g. just `{"commodity": "gas"}`): no grid
           connection at all. `site-consumption-capacity` and
           `site-production-capacity` default to 0, as *soft* constraints (a default
           breach price is filled in, so breaching is possible but penalized -- this
           relies on `relax-constraints`/`relax-site-capacity-constraints`, which
           default to True). `site-power-capacity` is left unlimited (unset).
        2. Only `consumption-price` given: assume a grid connection for consumption.
           `site-power-capacity` and `site-consumption-capacity` stay unlimited.
           `site-production-capacity` defaults to 0 (soft).
        3. Only `production-price` given: the mirror image of (2), for production.
        4. Only `site-consumption-capacity` given: `site-power-capacity` stays
           unlimited; `consumption-price` defaults to 0; `site-production-capacity`
           (and, transitively, `production-price`) default to 0.
        5. Only `site-production-capacity` given: the mirror image of (4).
        6. Only `site-power-capacity` given: a *hard* constraint at that capacity.
           `site-consumption-capacity` and `site-production-capacity` are both set
           equal to it (no breach price is filled in, so the constraint stays hard);
           `consumption-price` and `production-price` default to 0.

        As a safety net (since the scheduler requires a resolvable consumption
        price), `consumption-price` defaults to 0 if still unset after applying the
        rules above (`production-price` already falls back to `consumption-price`
        at the scheduler level, so no separate safety net is needed for it).

        A commodity context with no user-given price fields does not trip a spurious cross-currency error against a differently-currencied portfolio;
        its 0-price/breach-price fields instead inherit the portfolio's real currency where determinable (from a top-level price or a sibling commodity context).
        """

        has_consumption_price = "consumption-price" in original_data
        has_production_price = "production-price" in original_data
        has_consumption_capacity = "site-consumption-capacity" in original_data
        has_production_capacity = "site-production-capacity" in original_data
        has_power_capacity = "site-power-capacity" in original_data

        any_given = (
            has_consumption_price
            or has_production_price
            or has_consumption_capacity
            or has_production_capacity
            or has_power_capacity
        )

        # Record durably whether this commodity carries no user-given grid-connection signal at all --
        # neither prices nor capacity fields.
        # Only then may the scheduler treat it as an internal node (devices balancing each other).
        # A capacity field (cases 4-6) declares a grid connection,
        # so a commodity with a capacity but no price is NOT an internal node,
        # even though its prices get smart-defaulted to zero here.
        data["is_internal_node"] = not any_given

        currency = data.get("shared_currency_unit") or "EUR"
        zero_price = ur.Quantity(f"0 {currency}/MWh")
        zero_capacity = ur.Quantity("0 MW")

        # Case 6: site-power-capacity is the only field given -> hard constraint.
        if has_power_capacity and not (
            has_consumption_price
            or has_production_price
            or has_consumption_capacity
            or has_production_capacity
        ):
            power_capacity = data["ems_power_capacity_in_mw"]
            data.setdefault("ems_consumption_capacity_in_mw", power_capacity)
            data.setdefault("ems_production_capacity_in_mw", power_capacity)
            data.setdefault("consumption_price", zero_price)
            data.setdefault("production_price", zero_price)
            return data

        # Case 1: nothing given at all -> fully disconnected commodity.
        if not any_given:
            self._default_zero_capacity_as_soft_constraint(
                data, "ems_consumption_capacity_in_mw", zero_capacity
            )
            self._default_zero_capacity_as_soft_constraint(
                data, "ems_production_capacity_in_mw", zero_capacity
            )
            data.setdefault("consumption_price", zero_price)
            return data

        # Cases 2-5 and combinations thereof: fill in what's still missing, per
        # direction (consumption/production), independently.
        if not has_consumption_price and not has_consumption_capacity:
            self._default_zero_capacity_as_soft_constraint(
                data, "ems_consumption_capacity_in_mw", zero_capacity
            )
        if has_consumption_capacity and not has_consumption_price:
            data.setdefault("consumption_price", zero_price)

        if not has_production_price and not has_production_capacity:
            self._default_zero_capacity_as_soft_constraint(
                data, "ems_production_capacity_in_mw", zero_capacity
            )
        if has_production_capacity and not has_production_price:
            data.setdefault("production_price", zero_price)

        # Safety net: the scheduler requires a resolvable consumption price.
        data.setdefault("consumption_price", zero_price)

        return data

    def _default_zero_capacity_as_soft_constraint(
        self, data: dict, field: str, zero_capacity: ur.Quantity
    ):
        """Default a site capacity field to 0, as a *soft* constraint.

        Also fills in a default breach price for that direction (unless one was
        already set), so the 0 capacity is enforced as a soft constraint (breaching
        is possible, but penalized) rather than a hard, potentially infeasible, one.
        This mirrors FlexContextSchema.check_prices, but scoped to a single
        commodity context, and only fired for capacities defaulted here (not for
        capacities the caller explicitly set to 0).
        """
        if field in data:
            # Already set (e.g. by an earlier rule in this method); leave it as-is.
            return
        data[field] = zero_capacity

        breach_price_field = {
            "ems_consumption_capacity_in_mw": "ems_consumption_breach_price",
            "ems_production_capacity_in_mw": "ems_production_breach_price",
        }[field]
        if self.relaxation_asked_for(data, "relax_site_capacity_constraints"):
            currency = data.get("shared_currency_unit") or "EUR"
            shared_currency = ur.Quantity(currency)
            self.set_default_breach_prices(
                data,
                fields=[breach_price_field],
                price=10000 * shared_currency / ur.Quantity("kW"),
            )
        else:
            # Both relax flags default to relaxation being on, so ending up here can only be an explicit user choice:
            # either 'relax-site-capacity-constraints' or the umbrella 'relax-constraints' was explicitly set to False.
            # This 0 capacity thus ends up as a *hard* constraint, which is likely infeasible for any commodity with actual devices/flow.
            current_app.logger.warning(
                f"Commodity context '{data.get('commodity', 'electricity')}' has"
                f" its '{field}' defaulted to a 0 capacity, and relaxing site"
                " capacity constraints was explicitly turned off, so this ends up"
                " as a hard 0-capacity constraint, which is likely infeasible."
            )


class FlexContextSchema(SharedSchema):
    """This schema defines fields that provide context to the portfolio to be optimized."""

    # Whether loading fills in the default breach prices implied by the relax flags (see check_prices).
    fill_default_breach_prices = True

    # The single-dict flex-context form only supports the electricity commodity.
    # Other commodities must be defined via the `commodities` list.
    # Not part of the documented UI/OpenAPI fields.
    commodity = fields.Str(
        required=False,
        load_default="electricity",
        data_key="commodity",
        validate=validate.OneOf(
            ["electricity"],
            error="The top-level flex-context dict only supports the 'electricity' "
            "commodity. Use the `commodities` list to define other commodities.",
        ),
        metadata=dict(
            description="Commodity of the single-dict flex-context form; only 'electricity' is supported here. Use the `commodities` list to define other commodities.",
        ),
    )

    commodity_contexts = fields.Nested(
        CommodityFlexContextSchema,
        data_key="commodities",
        required=False,
        many=True,
        metadata=dict(
            description="For multi-commodity scheduling problems, the above fields can be set here per commodity.",
        ),
    )

    # Energy commitments
    # todo: deprecated since flexmeasures==0.23
    consumption_price_sensor = SensorIdField(data_key="consumption-price-sensor")
    production_price_sensor = SensorIdField(data_key="production-price-sensor")

    # todo: group by month start (MS), something like a commitment resolution, or a list of datetimes representing splits of the commitments
    aggregate_power = VariableQuantityField(
        to_unit="MW",
        data_key="aggregate-power",
        required=False,
        metadata=metadata.AGGREGATE_POWER.to_dict(),
    )

    @validates("aggregate_power")
    def validate_aggregate_power_is_sensor(
        self,
        aggregate_power: Sensor | SensorReference | list[dict] | ur.Quantity,
        **kwargs,
    ):
        if isinstance(aggregate_power, SensorReference):
            raise ValidationError(
                "The `aggregate-power` field cannot use source filters."
            )
        if not isinstance(aggregate_power, Sensor):
            raise ValidationError("The `aggregate-power` field can only be a Sensor.")

    @validates("commodity_contexts")
    def validate_commodity_contexts_unique(
        self, commodity_contexts: list[dict], **kwargs
    ):
        """Validate that each commodity is listed at most once.

        `_get_commodity_contexts` (storage.py) builds a dict keyed by commodity, so
        duplicate entries would otherwise silently overwrite each other.
        """
        commodities = [context["commodity"] for context in commodity_contexts]
        seen = set()
        duplicates = set()
        for commodity in commodities:
            if commodity in seen:
                duplicates.add(commodity)
            seen.add(commodity)
        if duplicates:
            raise ValidationError(
                f"Each commodity may only be listed once in `commodities`. Duplicate(s): {sorted(duplicates)}."
            )

    @validates("commodity_contexts")
    def validate_commodity_contexts_shared_currency(
        self, commodity_contexts: list[dict], **kwargs
    ):
        """Validate that all prices across commodity contexts share the same currency.

        Each commodity context already computed its own normalized ``shared_currency_unit``
        (a base-unit currency string, e.g. "EUR") via the inherited
        ``_try_to_convert_price_units`` schema-level validator. We simply compare those.
        """
        if not commodity_contexts:
            return

        shared_currency_unit = None

        for context in commodity_contexts:
            if context.get("shared_currency_unit_is_default"):
                # No user-given price fields in this context: its "EUR" currency is
                # just a fallback, not a real constraint, so don't let it clash with
                # a differently-currencied portfolio.
                continue
            context_currency_unit = context.get("shared_currency_unit")
            if context_currency_unit is None:
                continue
            if shared_currency_unit is None:
                shared_currency_unit = context_currency_unit
            elif not units_are_convertible(context_currency_unit, shared_currency_unit):
                raise ValidationError(
                    "all prices in the flex-context must share the same currency unit"
                    f" (found both '{shared_currency_unit}' and '{context_currency_unit}')"
                )

    # Note: we deliberately tolerate a `commodities` list combined with top-level commodity-specific (SharedSchema) fields.
    # Such top-level fields describe electricity.
    # When scheduling, collect_flex_config (see merge_flex_contexts) folds them into the electricity context, if one is listed;
    # otherwise, they stay at the top level, which then serves as the electricity context (see _get_commodity_contexts in storage.py).
    # Rejecting this mix would reject any asset that stores electricity fields at the top level next to commodity tabs.

    def _reconcile_commodity_context_currencies(self, data: dict) -> str:
        """Backfill price-free contexts' currency with the portfolio's real currency.

        Determines the portfolio's real (user-given) shared currency, if any: the
        top-level one, unless it's itself just a fallback (no user-given price
        fields at the top level), in which case falls back to the first
        non-default commodity context's currency, if any. Then rebases any
        price-free ("default currency") commodity context onto that real currency,
        so their 0-price/breach-price fills inherit it. Returns the (possibly
        just-updated) top-level `shared_currency_unit`.
        """
        commodity_contexts = data.get("commodity_contexts", []) or []
        real_shared_currency_unit = None
        if not data.get("shared_currency_unit_is_default"):
            real_shared_currency_unit = data["shared_currency_unit"]
        else:
            for context in commodity_contexts:
                if not context.get("shared_currency_unit_is_default"):
                    real_shared_currency_unit = context["shared_currency_unit"]
                    break

        if real_shared_currency_unit is not None and data.get(
            "shared_currency_unit_is_default"
        ):
            data["shared_currency_unit"] = real_shared_currency_unit
            data["shared_currency_unit_is_default"] = False

        if real_shared_currency_unit is not None:
            for context in commodity_contexts:
                if context.get("shared_currency_unit_is_default"):
                    self._rebase_default_context_currency(
                        context, real_shared_currency_unit
                    )

        return data["shared_currency_unit"]

    def _check_deprecated_price_sensor_migration(self, data: dict, original_data: dict):
        """New price fields can only be used after updating to consumption-price/production-price."""
        field_map = {
            field.data_key: field_var
            for field_var, field in self.declared_fields.items()
        }
        # Only count fields that were explicitly passed (not filled in by a load_default,
        # such as relax-constraints, which defaults to True).
        if any(
            field in original_data and data.get(field_map[field])
            for field in (
                "soc-minima-breach-price",
                "soc-maxima-breach-price",
                "soc-delta-breach-price",
                "site-consumption-breach-price",
                "site-production-breach-price",
                "site-peak-consumption-price",
                "site-peak-production-price",
                "relax-constraints",
                "relax-soc-constraints",
                "relax-capacity-constraints",
                "relax-site-capacity-constraints",
                "consumption-breach-price",
                "production-breach-price",
            )
        ):
            if field_map["consumption-price-sensor"] in data:
                raise ValidationError(
                    f"""Please switch to using `consumption-price: {{"sensor": {data[field_map["consumption-price-sensor"]].id}}}`."""
                )
            if field_map["production-price-sensor"] in data:
                raise ValidationError(
                    f"""Please switch to using `production-price: {{"sensor": {data[field_map["production-price-sensor"]].id}}}`."""
                )

    @validates_schema(pass_original=True)
    def check_prices(self, data: dict, original_data: dict, **kwargs):
        """Check assumptions about prices.

        1. The flex-context must contain at most 1 consumption price and at most 1 production price field.
        2. All prices must share the same currency.
        """

        # The flex-context must contain at most 1 consumption price and at most 1 production price field
        if "consumption_price_sensor" in data and "consumption_price" in data:
            raise ValidationError(
                "Must pass either consumption-price or consumption-price-sensor."
            )
        if "production_price_sensor" in data and "production_price" in data:
            raise ValidationError(
                "Must pass either production-price or production-price-sensor."
            )

        self._check_deprecated_price_sensor_migration(data, original_data)

        # make sure that the prices fields are valid price units

        # All prices must share the same unit
        data = self._try_to_convert_price_units(data, original_data)
        self._reconcile_commodity_context_currencies(data)

        # Also check that top-level prices share their currency with any per-commodity contexts
        for context in data.get("commodity_contexts", []) or []:
            if context.get("shared_currency_unit_is_default"):
                # Already reconciled (or left as a harmless fallback, if no real
                # currency was determinable anywhere) by
                # _reconcile_commodity_context_currencies above.
                continue
            context_currency_unit = context.get("shared_currency_unit")
            if context_currency_unit is None:
                continue
            if not units_are_convertible(
                context_currency_unit, data["shared_currency_unit"]
            ):
                raise ValidationError(
                    "all prices in the flex-context must share the same currency unit"
                    f" (found both '{data['shared_currency_unit']}' at the top level and"
                    f" '{context_currency_unit}' in a commodity context)",
                    field_name="commodities",
                )

        if not self.fill_default_breach_prices:
            # This schema does not fill them at all (see fill_default_breach_prices)
            return data

        # Skip filling the top-level default breach prices when:
        # - the deprecated price sensor fields are used (those predate relaxation support;
        #   filling defaults would silently change legacy behaviour), or
        # - the shared currency is not an actual currency (e.g. a mis-united price field slipped through _try_to_convert_price_units);
        #   filling defaults in a nonsense currency would misattribute unit errors to the breach price fields in downstream validation (e.g. DBFlexContextSchema).
        # The commodity contexts below do not inherit this skip: a deprecated price sensor only concerns the top level.
        if (
            "consumption_price_sensor" not in data
            and "production_price_sensor" not in data
            and is_currency_unit(data["shared_currency_unit"])
        ):
            self.set_default_breach_prices_where_relaxed(data)

        # Each commodity context gets the default breach prices of the constraints it asks to relax,
        # as the scheduler reads the breach prices for a device (and for the site) from the context of its commodity.
        commodity_flex_context_schema = CommodityFlexContextSchema()
        for context in data.get("commodity_contexts", []) or []:
            if is_currency_unit(context["shared_currency_unit"]):
                commodity_flex_context_schema.set_default_breach_prices_where_relaxed(
                    context
                )

        return data


EXAMPLE_UNIT_TYPES: Dict[str, list[str]] = {
    "commodity": ["electricity", "gas"],
    "energy-price": ["EUR/MWh", "JPY/kWh", "USD/MWh", "and other currencies."],
    "power-price": ["EUR/kW", "JPY/kW", "USD/kW", "and other currencies."],
    "power": ["MW", "kW"],
    "energy": ["MWh", "kWh"],
    "boolean": ["Boolean"],
    "efficiency": ["%"],
}

UI_FLEX_CONTEXT_SCHEMA: Dict[str, Dict[str, Any]] = {
    "aggregate-consumption": {
        "default": None,
        "description": rst_to_openapi(metadata.AGGREGATE_CONSUMPTION.description),
        "example-units": EXAMPLE_UNIT_TYPES["power"],
    },
    "aggregate-production": {
        "default": None,
        "description": rst_to_openapi(metadata.AGGREGATE_PRODUCTION.description),
        "example-units": EXAMPLE_UNIT_TYPES["power"],
    },
    "consumption-price": {
        "default": None,  # Refers to default value of the field
        "description": rst_to_openapi(metadata.CONSUMPTION_PRICE.description),
        "example-units": EXAMPLE_UNIT_TYPES["energy-price"],
    },
    "production-price": {
        "default": None,
        "description": rst_to_openapi(metadata.PRODUCTION_PRICE.description),
        "example-units": EXAMPLE_UNIT_TYPES["energy-price"],
    },
    "site-power-capacity": {
        "default": None,
        "description": rst_to_openapi(metadata.SITE_POWER_CAPACITY.description),
        "example-units": ["kVA", "MVA"] + EXAMPLE_UNIT_TYPES["power"],
    },
    "site-production-capacity": {
        "default": None,
        "description": rst_to_openapi(metadata.SITE_PRODUCTION_CAPACITY.description),
        "example-units": EXAMPLE_UNIT_TYPES["power"],
    },
    "site-consumption-capacity": {
        "default": None,
        "description": rst_to_openapi(metadata.SITE_CONSUMPTION_CAPACITY.description),
        "example-units": EXAMPLE_UNIT_TYPES["power"],
    },
    "soc-minima-breach-price": {
        "default": None,
        "description": rst_to_openapi(metadata.SOC_MINIMA_BREACH_PRICE.description),
        "example-units": EXAMPLE_UNIT_TYPES["energy-price"],
    },
    "soc-maxima-breach-price": {
        "default": None,
        "description": rst_to_openapi(metadata.SOC_MAXIMA_BREACH_PRICE.description),
        "example-units": EXAMPLE_UNIT_TYPES["energy-price"],
    },
    "soc-delta-breach-price": {
        "default": None,
        "description": rst_to_openapi(metadata.SOC_DELTA_BREACH_PRICE.description),
        "example-units": EXAMPLE_UNIT_TYPES["energy-price"],
    },
    "consumption-breach-price": {
        "default": None,
        "description": rst_to_openapi(metadata.CONSUMPTION_BREACH_PRICE.description),
        "example-units": EXAMPLE_UNIT_TYPES["power-price"],
    },
    "production-breach-price": {
        "default": None,
        "description": rst_to_openapi(metadata.PRODUCTION_BREACH_PRICE.description),
        "example-units": EXAMPLE_UNIT_TYPES["power-price"],
    },
    "site-consumption-breach-price": {
        "default": None,
        "description": rst_to_openapi(
            metadata.SITE_CONSUMPTION_BREACH_PRICE.description
        ),
        "example-units": EXAMPLE_UNIT_TYPES["power-price"],
    },
    "site-production-breach-price": {
        "default": None,
        "description": rst_to_openapi(
            metadata.SITE_PRODUCTION_BREACH_PRICE.description
        ),
        "example-units": EXAMPLE_UNIT_TYPES["power-price"],
    },
    "site-peak-consumption": {
        "default": None,
        "description": rst_to_openapi(metadata.SITE_PEAK_CONSUMPTION.description),
        "example-units": EXAMPLE_UNIT_TYPES["power"],
    },
    "site-peak-production": {
        "default": None,
        "description": rst_to_openapi(metadata.SITE_PEAK_PRODUCTION.description),
        "example-units": EXAMPLE_UNIT_TYPES["power"],
    },
    "site-peak-consumption-price": {
        "default": None,
        "description": rst_to_openapi(metadata.SITE_PEAK_CONSUMPTION_PRICE.description),
        "example-units": EXAMPLE_UNIT_TYPES["power-price"],
    },
    "site-peak-production-price": {
        "default": None,
        "description": rst_to_openapi(metadata.SITE_PEAK_PRODUCTION_PRICE.description),
        "example-units": EXAMPLE_UNIT_TYPES["power-price"],
    },
    "inflexible-consumption": {
        "default": [],
        "description": rst_to_openapi(metadata.INFLEXIBLE_CONSUMPTION.description),
        "example-units": EXAMPLE_UNIT_TYPES["power"],
    },
    "inflexible-production": {
        "default": [],
        "description": rst_to_openapi(metadata.INFLEXIBLE_PRODUCTION.description),
        "example-units": EXAMPLE_UNIT_TYPES["power"],
    },
    "commitments": {
        "default": None,
        "description": rst_to_openapi(metadata.COMMITMENTS.description),
        "example-units": EXAMPLE_UNIT_TYPES["power"],
    },
    "priorities": {
        "default": None,
        "description": rst_to_openapi(metadata.PRIORITIES.description),
        "example-units": EXAMPLE_UNIT_TYPES["energy-price"],
    },
    "aggregate-power": {
        "default": None,
        "description": rst_to_openapi(metadata.AGGREGATE_POWER.description),
        "example-units": EXAMPLE_UNIT_TYPES["power"],
    },
}

# Mark which flex-context fields can also be set within each entry of the
# commodities list (i.e. which fields CommodityFlexContextSchema shares),
# so the UI editor can offer the right fields per commodity tab.
_COMMODITY_CONTEXT_DATA_KEYS = {
    schema_field.data_key or field_name
    for field_name, schema_field in CommodityFlexContextSchema().fields.items()
}
for _field_name, _entry in UI_FLEX_CONTEXT_SCHEMA.items():
    _entry["per-commodity"] = _field_name in _COMMODITY_CONTEXT_DATA_KEYS

# Per-field UI presentation info for the storage flex-model editor.
#
# This registry does NOT define which flex-model fields exist: the field/key set
# is derived from ``DBStorageFlexModelSchema`` (the single source of truth) by
# ``_build_ui_flex_model_schema`` below. This registry only supplies the UI
# presentation values (default, description, editor type token + help string, and
# example units) for each field. Adding a field to the DB schema without a matching
# entry here therefore fails loudly at import time (see the builder), instead of
# silently breaking DB<->UI parity and only surfacing in a full CI run.
_UI_FLEX_MODEL_PRESENTATION: Dict[str, Dict[str, Any]] = {
    "consumption": {
        "default": None,
        "description": rst_to_openapi(metadata.CONSUMPTION.description),
        "types": {
            "backend": "typeTwo",
            "ui": "A sensor which records the scheduled consumption.",
        },
        "example-units": EXAMPLE_UNIT_TYPES["power"],
    },
    "production": {
        "default": None,
        "description": rst_to_openapi(metadata.PRODUCTION.description),
        "types": {
            "backend": "typeTwo",
            "ui": "A sensor which records the scheduled production.",
        },
        "example-units": EXAMPLE_UNIT_TYPES["power"],
    },
    "soc-min": {
        "default": None,
        "description": rst_to_openapi(metadata.SOC_MIN.description),
        "types": {
            "backend": "typeThree",
            "ui": "One fixed value or a dynamic signal (via a sensor).",
        },
        "example-units": EXAMPLE_UNIT_TYPES["energy"],
    },
    "soc-max": {
        "default": None,
        "description": rst_to_openapi(metadata.SOC_MAX.description),
        "types": {
            "backend": "typeThree",
            "ui": "One fixed value or a dynamic signal (via a sensor).",
        },
        "example-units": EXAMPLE_UNIT_TYPES["energy"],
    },
    "soc-minima": {
        "default": None,
        "description": rst_to_openapi(metadata.SOC_MINIMA.description),
        "types": {
            "backend": "typeTwo",
            "ui": "A sensor which records the state of charge.",
        },
        "example-units": EXAMPLE_UNIT_TYPES["energy"],
    },
    "soc-maxima": {
        "default": None,
        "description": rst_to_openapi(metadata.SOC_MAXIMA.description),
        "types": {
            "backend": "typeTwo",
            "ui": "A sensor which records the state of charge.",
        },
        "example-units": EXAMPLE_UNIT_TYPES["energy"],
    },
    "soc-targets": {
        "default": None,
        "description": rst_to_openapi(metadata.SOC_TARGETS.description),
        "types": {
            "backend": "typeTwo",
            "ui": "A sensor which records the state of charge.",
        },
        "example-units": EXAMPLE_UNIT_TYPES["energy"],
    },
    "state-of-charge": {
        "default": None,
        "description": rst_to_openapi(metadata.STATE_OF_CHARGE.description),
        "types": {
            "backend": "typeTwo",
            "ui": "A sensor which records the state of charge.",
        },
        "example-units": EXAMPLE_UNIT_TYPES["energy"],
    },
    "soc-gain": {
        "default": [],
        "description": rst_to_openapi(metadata.SOC_GAIN.description),
        "types": {
            "backend": "typeFour",
            "ui": "Multiple settings possible - either fixed values or dynamic signals (via a sensor).",
        },
        "example-units": EXAMPLE_UNIT_TYPES["power"],
    },
    "soc-usage": {
        "default": [],
        "description": rst_to_openapi(metadata.SOC_USAGE.description),
        "types": {
            "backend": "typeFour",
            "ui": "Multiple settings possible - either fixed values or dynamic signals (via a sensor).",
        },
        "example-units": EXAMPLE_UNIT_TYPES["power"],
    },
    "soc-value-at-end": {
        "default": None,
        "description": rst_to_openapi(metadata.SOC_VALUE_AT_END.description),
        "types": {
            "backend": "typeThree",
            "ui": "One fixed value or a dynamic signal (via a sensor).",
        },
        "example-units": EXAMPLE_UNIT_TYPES["energy-price"],
    },
    "roundtrip-efficiency": {
        "default": None,
        "description": rst_to_openapi(metadata.ROUNDTRIP_EFFICIENCY.description),
        "types": {
            "backend": "typeFive",
            "ui": "Fixed value only.",
        },
        "example-units": EXAMPLE_UNIT_TYPES["efficiency"],
    },
    "charging-efficiency": {
        "default": None,
        "description": rst_to_openapi(metadata.CHARGING_EFFICIENCY.description),
        "types": {
            "backend": "typeThree",
            "ui": "One fixed value or a dynamic signal (via a sensor).",
        },
        "example-units": EXAMPLE_UNIT_TYPES["efficiency"],
    },
    "discharging-efficiency": {
        "default": None,
        "description": rst_to_openapi(metadata.DISCHARGING_EFFICIENCY.description),
        "types": {
            "backend": "typeThree",
            "ui": "One fixed value or a dynamic signal (via a sensor).",
        },
        "example-units": EXAMPLE_UNIT_TYPES["efficiency"],
    },
    "storage-efficiency": {
        "default": None,
        "description": rst_to_openapi(metadata.STORAGE_EFFICIENCY.description),
        "types": {
            "backend": "typeThree",
            "ui": "One fixed value or a dynamic signal (via a sensor).",
        },
        "example-units": EXAMPLE_UNIT_TYPES["efficiency"],
    },
    "prefer-charging-sooner": {
        "default": None,
        "description": rst_to_openapi(metadata.PREFER_CHARGING_SOONER.description),
        "types": {
            "backend": "typeOne",
            "ui": "Boolean option only.",
        },
        "example-units": EXAMPLE_UNIT_TYPES["boolean"],
    },
    "react": {
        "default": None,
        "description": rst_to_openapi(metadata.REACT.description),
        "types": {
            "backend": "typeOne",
            "ui": "Boolean option only.",
        },
        "example-units": EXAMPLE_UNIT_TYPES["boolean"],
    },
    "prefer-curtailing-later": {
        "default": None,
        "description": rst_to_openapi(metadata.PREFER_CURTAILING_LATER.description),
        "types": {
            "backend": "typeOne",
            "ui": "Boolean option only.",
        },
        "example-units": EXAMPLE_UNIT_TYPES["boolean"],
    },
    "power-capacity": {
        "default": None,
        "description": rst_to_openapi(metadata.POWER_CAPACITY.description),
        "types": {
            "backend": "typeThree",
            "ui": "One fixed value or a dynamic signal (via a sensor).",
        },
        "example-units": EXAMPLE_UNIT_TYPES["power"],
    },
    "consumption-capacity": {
        "default": None,
        "description": rst_to_openapi(metadata.CONSUMPTION_CAPACITY.description),
        "types": {
            "backend": "typeThree",
            "ui": "One fixed value or a dynamic signal (via a sensor).",
        },
        "example-units": EXAMPLE_UNIT_TYPES["power"],
    },
    "production-capacity": {
        "default": None,
        "description": rst_to_openapi(metadata.PRODUCTION_CAPACITY.description),
        "types": {
            "backend": "typeThree",
            "ui": "One fixed value or a dynamic signal (via a sensor).",
        },
        "example-units": EXAMPLE_UNIT_TYPES["power"],
    },
    "group": {
        "default": None,
        "description": rst_to_openapi(metadata.GROUP.description),
        "types": {
            "backend": "typeTwo",
            "ui": "A power sensor or an asset representing a group of devices; a sensor-referenced group also records the group's scheduled aggregate power, while an asset-referenced group records it via its own consumption/production output sensors.",
        },
        "example-units": EXAMPLE_UNIT_TYPES["power"],
    },
    "commodity": {
        "default": "electricity",
        "description": rst_to_openapi(metadata.COMMODITY_FLEX_MODEL.description),
        "types": {
            "backend": "typeOne",
            "ui": "One fixed value only.",
        },
        "example-units": EXAMPLE_UNIT_TYPES["commodity"],
    },
    "coupling": {
        "default": None,
        "description": rst_to_openapi(metadata.COUPLING.description),
        "types": {
            "backend": "typeOne",
            "ui": "One fixed value only (a coupling-group name shared by a converter's commodity ports).",
        },
        "example-units": ['a coupling-group name, e.g. "CHP"'],
    },
    "coupling-coefficient": {
        "default": 1.0,
        "description": rst_to_openapi(metadata.COUPLING_COEFFICIENT.description),
        "types": {
            "backend": "typeOne",
            "ui": "One fixed value only (a positive number).",
        },
        "example-units": ["a number, e.g. 0.5"],
    },
    "priority": {
        "default": None,
        "description": rst_to_openapi(metadata.PRIORITY.description),
        "types": {
            "backend": "typeOne",
            "ui": "One fixed value only (a priority name listed in the flex-context's priorities).",
        },
        "example-units": ['a priority name, e.g. "high"'],
    },
    "inflexible-consumption": {
        "default": None,
        "description": rst_to_openapi(metadata.INFLEXIBLE_CONSUMPTION.description),
        "types": {
            "backend": "typeTwo",
            "ui": "A sensor recording this inflexible device's power (positive is consumption).",
        },
        "example-units": EXAMPLE_UNIT_TYPES["power"],
    },
    "inflexible-production": {
        "default": None,
        "description": rst_to_openapi(metadata.INFLEXIBLE_PRODUCTION.description),
        "types": {
            "backend": "typeTwo",
            "ui": "A sensor recording this inflexible device's power (positive is production).",
        },
        "example-units": EXAMPLE_UNIT_TYPES["power"],
    },
}


def _build_ui_flex_model_schema() -> Dict[str, Dict[str, Any]]:
    """Build the UI flex-model schema from the DB storage flex-model schema.

    ``DBStorageFlexModelSchema`` is the single source of truth for which flex-model
    fields exist. For each of its fields we look up the UI presentation info in
    ``_UI_FLEX_MODEL_PRESENTATION``. If a DB field has no presentation entry, we
    raise right here (at import time), so a newly added flex-model field can no
    longer silently break DB<->UI parity (it fails immediately, with a clear
    message pointing at the fix, rather than only in a full CI run).
    """
    # Imported lazily to avoid an import cycle at module load time.
    from flexmeasures.data.schemas.scheduling.storage import DBStorageFlexModelSchema

    schema: Dict[str, Dict[str, Any]] = {}
    missing: list[str] = []
    for field_name, field in DBStorageFlexModelSchema().fields.items():
        key = field.data_key or field_name
        entry = _UI_FLEX_MODEL_PRESENTATION.get(key)
        if entry is None:
            missing.append(key)
            continue
        schema[key] = entry
    if missing:
        raise ValueError(
            "Missing UI presentation info for DBStorageFlexModelSchema field(s): "
            f"{missing}. Add an entry for each in `_UI_FLEX_MODEL_PRESENTATION` "
            "(flexmeasures/data/schemas/scheduling/__init__.py) so the UI flex-model "
            "editor stays in sync with the DB flex-model schema."
        )
    return schema


# Derived from the DB schema, so the DB schema is the single source of truth for
# which flex-model fields the UI editor exposes (see _build_ui_flex_model_schema).
UI_FLEX_MODEL_SCHEMA: Dict[str, Dict[str, Any]] = _build_ui_flex_model_schema()


class DBFlexContextSchema(FlexContextSchema, NoTimeSeriesSpecs):
    # A stored asset flex-context is only validated here (never scheduled directly),
    # so it should not silently bake in the default breach prices implied by the relax flags.
    # Those defaults are applied at scheduling time instead,
    # after the stored flex-context is merged with the one passed in the scheduling request.
    fill_default_breach_prices = False

    commitments = fields.Nested(
        DBCommitmentSchema, data_key="commitments", required=False, many=True
    )
    priorities = fields.Nested(
        DBPrioritySchema,
        data_key="priorities",
        required=False,
        many=True,
        metadata=metadata.PRIORITIES.to_dict(),
    )
    mapped_schema_keys = {
        field: FlexContextSchema().declared_fields[field].data_key
        for field in FlexContextSchema().declared_fields
    }

    @validates_schema
    def forbid_deprecated_price_sensors_next_to_an_electricity_context(
        self, data: dict, **kwargs
    ):
        """Refuse to store a deprecated price sensor at the top level next to a listed electricity context.

        Once an electricity context is listed, the top-level fields are folded into it (see merge_flex_contexts),
        and a commodity context does not support the deprecated price sensor fields,
        so scheduling would always reject such a flex-context. Refusing it here says so when it is stored.
        """
        if not any(
            context.get("commodity") == "electricity"
            for context in data.get("commodity_contexts", []) or []
        ):
            return
        for field in ("consumption_price_sensor", "production_price_sensor"):
            if field in data:
                key = self.mapped_schema_keys[field]
                replacement = key.removesuffix("-sensor")
                raise ValidationError(
                    f"The deprecated `{key}` field cannot be stored next to an electricity context in `commodities`, "
                    "as the top-level fields are folded into that context, which does not support it. "
                    f'Use `{replacement}` in the electricity context instead, e.g. `"{replacement}": {{"sensor": <id>}}`.',
                    field_name=key,
                )

    @validates_schema
    def validate_fields_unit(self, data: dict, **kwargs):
        """Check that each field value has a valid unit."""

        self._validate_price_fields(data)
        self._validate_power_fields(data)
        self._validate_inflexible_device_sensors(data)

    def _validate_price_fields(self, data: dict):
        """Validate price fields."""
        energy_price_fields = [
            "consumption_price",
            "production_price",
            "soc_minima_breach_price",
            "soc_maxima_breach_price",
            "soc_delta_breach_price",
        ]
        capacity_price_fields = [
            "consumption_breach_price",
            "production_breach_price",
            "ems_consumption_breach_price",
            "ems_production_breach_price",
            "ems_peak_consumption_price",
            "ems_peak_production_price",
        ]

        # Check that consumption and production prices are Sensors
        self._forbid_fixed_prices(data)

        for field in energy_price_fields:
            if field in data:
                self._validate_field(data, "energy price", field, is_energy_price_unit)
        for field in capacity_price_fields:
            if field in data:
                self._validate_field(
                    data, "capacity price", field, is_capacity_price_unit
                )

    def _validate_power_fields(self, data: dict):
        """Validate power fields."""
        power_fields = [
            "ems_power_capacity_in_mw",
            "ems_production_capacity_in_mw",
            "ems_consumption_capacity_in_mw",
            "ems_peak_consumption_in_mw",
            "ems_peak_production_in_mw",
        ]

        for field in power_fields:
            if field in data:
                self._validate_field(data, "power", field, is_power_unit)

    def _validate_field(self, data: dict, field_type: str, field: str, unit_validator):
        """Validate fields based on type and unit validator."""

        if isinstance(data[field], ur.Quantity):
            if not unit_validator(str(data[field].units)):
                raise ValidationError(
                    f"{field_type.capitalize()} field '{self.mapped_schema_keys[field]}' must have {indefinite_article(field_type)} {field_type} unit.",
                    field_name=self.mapped_schema_keys[field],
                )
        elif isinstance(data[field], (Sensor, SensorReference)):
            if not unit_validator(data[field].unit):
                raise ValidationError(
                    f"{field_type.capitalize()} field '{self.mapped_schema_keys[field]}' must have {indefinite_article(field_type)} {field_type} unit.",
                    field_name=self.mapped_schema_keys[field],
                )

    def _validate_inflexible_device_sensors(self, data: dict):
        """Validate inflexible device sensors (both Sensor and SensorReference entries)."""
        for field in (
            "inflexible_device_sensors",
            "inflexible_consumption",
            "inflexible_production",
        ):
            for sensor in data.get(field, []):
                if not is_power_unit(sensor.unit) and not is_energy_unit(sensor.unit):
                    raise ValidationError(
                        f"Inflexible device sensor '{sensor.id}' must have a power or energy unit.",
                        field_name=self.mapped_schema_keys[field],
                    )

    def _forbid_fixed_prices(self, data: dict, **kwargs):
        """Do not allow fixed consumption price or fixed production price in the flex-context fields saved in the db.

        This is a temporary restriction as future iterations will allow fixed prices on these fields as well.
        """
        if "consumption_price" in data and isinstance(
            data["consumption_price"], ur.Quantity
        ):
            raise ValidationError(
                "Fixed prices are not currently supported for consumption-price in flex-context fields in the DB.",
                field_name="consumption-price",
            )

        if "production_price" in data and isinstance(
            data["production_price"], ur.Quantity
        ):
            raise ValidationError(
                "Fixed prices are not currently supported for production-price in flex-context fields in the DB.",
                field_name="production-price",
            )


# One UI description per backend type token (same tokens as UI_FLEX_MODEL_SCHEMA uses).
UI_TYPE_DESCRIPTIONS: Dict[str, str] = {
    "typeOne": "One fixed value only.",
    "typeTwo": "One dynamic signal (via a sensor) only.",
    "typeThree": "One fixed value or a dynamic signal (via a sensor).",
    "typeFour": "A list of sensors.",
    "typeFive": "One fixed string value only.",
    "typeSix": "A list of structured entries.",
}


def _derive_backend_type(schema_field: fields.Field) -> str:
    """Derive the UI editor's backend type token from a marshmallow field."""
    if isinstance(schema_field, fields.Bool):
        return "typeOne"
    if isinstance(schema_field, fields.List):
        return "typeFour"
    if isinstance(schema_field, fields.Nested):
        return "typeSix" if schema_field.many else "typeTwo"
    if isinstance(schema_field, VariableQuantityField):
        return "typeThree"
    if isinstance(schema_field, fields.Str):
        return "typeFive"
    raise NotImplementedError(
        f"Cannot derive a UI type for field {schema_field.data_key}."
    )


# Fill in the "types" of each UI flex-context schema entry by deriving them
# from the corresponding DBFlexContextSchema field, so the UI editor stays in
# sync with what the DB schema actually accepts.
_db_flex_context_fields: Dict[str, fields.Field] = {
    schema_field.data_key or field_name: schema_field
    for field_name, schema_field in DBFlexContextSchema().fields.items()
}
for _field_name, _entry in UI_FLEX_CONTEXT_SCHEMA.items():
    _backend_type = _derive_backend_type(_db_flex_context_fields[_field_name])
    if _field_name in ("consumption-price", "production-price", "aggregate-power"):
        # Fixed prices are forbidden when storing the flex-context in the DB
        # (see DBFlexContextSchema._forbid_fixed_prices), and aggregate-power
        # must reference a sensor (see validate_aggregate_power_is_sensor),
        # so the editor only offers a sensor for these fields.
        _backend_type = "typeTwo"
    _entry["types"] = {
        "backend": _backend_type,
        "ui": UI_TYPE_DESCRIPTIONS[_backend_type],
    }


class MultiSensorFlexModelSchema(Schema):
    """

    This schema is agnostic to the underlying type of flex-model, which is governed by the chosen Scheduler instead.
    Therefore, the underlying type of flex-model is not deserialized.

    So:

        {
            "sensor": 1,
            "soc-at-start": "10 kWh"
        }

    becomes:

        {
            "sensor": <Sensor 1>,
            "sensor_flex_model": {
                "soc-at-start": "10 kWh"
            }
        }
    """

    sensor = SensorIdField(required=False)
    asset = GenericAssetIdField(required=False)
    # it's up to the Scheduler to deserialize the underlying flex-model
    sensor_flex_model = fields.Dict(data_key="sensor-flex-model")

    @validates_schema
    def ensure_sensor_or_asset(self, data, **kwargs):
        if (
            "sensor" in data
            and "asset" in data
            and data["sensor"].asset != data["asset"]
        ):
            raise ValidationError("Sensor does not belong to asset.")
        # if (
        #     "state-of-charge" in data["sensor_flex_model"]
        #     and "asset" in data
        #     and data["sensor_flex_model"]["state-of-charge"].asset != data["asset"]
        # ):
        #     raise ValidationError("Sensor does not belong to asset.")
        if (
            "sensor" not in data
            and "state-of-charge" not in data["sensor_flex_model"]
            and "asset" not in data
        ):
            raise ValidationError("Specify either a sensor or an asset.")

    @pre_load
    def unwrap_envelope(self, data, **kwargs):
        """Any field other than 'sensor' and 'asset' becomes part of the sensor's flex-model."""
        extra = {}
        rest = {}
        for k, v in data.items():
            if k not in self.fields:
                extra[k] = v
            else:
                rest[k] = v
        return {"sensor-flex-model": extra, **rest}

    @post_dump
    def wrap_with_envelope(self, data, **kwargs):
        """Any field in the 'sensor-flex-model' field becomes a main field."""
        sensor_flex_model = data.pop("sensor-flex-model", {})
        return dict(**data, **sensor_flex_model)


class AssetTriggerSchema(Schema):
    """
    Example:
        {
            "start": "2025-01-21T15:00+01",
            "flex-model": [
                {
                    "sensor": 1,
                    "soc-at-start": "10 kWh"
                },
                {
                    "sensor": 2,
                    "soc-at-start": "20 kWh"
                },
            ]
        }

    This schema is also used outside of the (versioned) API, e.g. by the CLI,
    so it stays canonical (no legacy field-name aliasing here). API-version-
    specific backward compatibility, such as accepting the legacy
    `force_new_job_creation` field name, is layered on top in
    `flexmeasures/api/v3_0/assets.py` (`AssetTriggerSchemaV3`), so it can be
    deleted in one place once v3_0 is sunset, without touching this shared
    domain schema.
    """

    asset = GenericAssetIdField(
        data_key="id",
        metadata=dict(
            description="ID of the asset that is requested to be scheduled. Together with its children and their further offspring, the asset may represent a tree of assets, in which case the whole asset tree will be taken into account.",
        ),
    )
    start_of_schedule = AwareDateTimeField(
        data_key="start",
        format="iso",
        required=True,
        metadata=dict(
            description="Start time of the schedule, in ISO 8601 datetime format.",
            example="2026-01-15T10:00+01:00",
        ),
    )
    belief_time = AwareDateTimeField(
        format="iso",
        data_key="prior",
        description="The scheduler is only allowed to take into account sensor data that has been recorded prior to this [belief time](https://flexmeasures.readthedocs.io/latest/concepts/time-series-and-beliefs.html#beliefs-and-their-recording-time). "
        "By default, the most recent sensor data is used. This field is especially useful for running simulations.",
        example="2026-01-15T10:00+01:00",
    )
    duration = PlanningDurationField(
        load_default=PlanningDurationField.load_default,
        metadata=dict(
            description="The duration for which to create the schedule, also known as the planning horizon, in ISO 8601 duration format.",
            example="PT24H",
        ),
    )
    resolution = ResolutionField(
        metadata=dict(
            description="The resolution of the requested schedule in ISO 8601 duration format. "
            "This governs how often setpoints are allowed to change. "
            "Note that the resulting schedule is still saved in the resolution of each individual sensor.",
            example="PT2H",
        )
    )
    flex_model = fields.List(
        fields.Nested(MultiSensorFlexModelSchema()),
        data_key="flex-model",
        load_default=[],
    )
    flex_context = fields.Raw(
        required=False,
        data_key="flex-context",
        load_default={},
    )
    sequential = fields.Bool(
        load_default=False,
        metadata=dict(
            description="If true, each asset within the asset tree is scheduled one after the other, where the next schedule takes into account the previously scheduled assets as inflexible device.",
        ),
    )
    force_new_job_creation = fields.Boolean(
        data_key="force-new-job-creation",
        required=False,
        metadata=dict(
            description="If True, this bypasses the cache that the server keeps for results of scheduling jobs. This cache helps prevents redundant computation when schedules with the exact same request parameters are triggered.",
        ),
    )

    @validates_schema
    def validate_schedule_durations(self, data, **kwargs):
        """Require a positive horizon and a positive fixed resolution."""
        start = data["start_of_schedule"]
        duration = DurationField.ground_from(data["duration"], start)
        if duration <= timedelta(0):
            raise ValidationError(
                "Schedule duration must be positive.", field_name="duration"
            )
        data["duration"] = duration

        resolution = data.get("resolution")
        if resolution is not None and (
            not isinstance(resolution, timedelta) or resolution <= timedelta(0)
        ):
            raise ValidationError(
                "Schedule resolution must be a positive, fixed duration.",
                field_name="resolution",
            )

    @pre_load
    def normalize_flex_context_format(self, data, **kwargs):
        """Normalize flex_context to always be a dict.

        Accepts both:
        - Single commodity dict: {"commodity": "electricity", ...}
        - List of commodity dicts: [{"commodity": "electricity", ...}, {"commodity": "heat", ...}]
        - MultiDict with multiple 'flex-context' entries (when JSON list is parsed by webargs)

        If a list is provided, it is wrapped under the 'commodities' field.
        If a dict is provided, it is kept as-is.
        This ensures downstream code always sees a dict structure.
        """
        if "flex-context" in data:
            raw_flex_context = data.get("flex-context")

            # Check if data is a MultiDict with multiple 'flex-context' entries
            # This happens when JSON contains a list which webargs converts to multiple entries
            if hasattr(data, "getlist"):
                # MultiDict case - get all values for 'flex-context'
                flex_contexts = data.getlist("flex-context")
                if len(flex_contexts) > 1:
                    # Multiple commodities: wrap in a dict with commodity_contexts field
                    data["flex-context"] = {"commodities": flex_contexts}
                # If only 1 entry, leave as-is (it's already a dict)
            elif isinstance(raw_flex_context, list):
                # Regular list case
                data["flex-context"] = {"commodities": raw_flex_context}
            # else: already a dict, leave as-is

            # By now, flex-context should always be normalized to a dict. If it isn't
            # (e.g. a bare string or number was passed), raise a 422 here instead of
            # letting downstream code fail with a TypeError.
            if not isinstance(data["flex-context"], dict):
                raise ValidationError(
                    "`flex-context` must be an object, or a list of objects.",
                    field_name="flex-context",
                )
        return data

    @validates_schema
    def check_flex_model_sensors(self, data, **kwargs):
        """Verify that the flex-model's sensors live under the asset for which a schedule is triggered."""
        asset = data["asset"]
        sensors = []
        for sensor_flex_model in data.get("flex_model", []):
            sensor = sensor_flex_model.get("sensor")
            if sensor is None:
                # Asset-only entries (e.g. an asset-referenced `group` entry) carry no
                # sensor of their own; nothing to check here.
                continue
            if sensor in sensors:
                raise FMValidationError(
                    f"Sensor {sensor_flex_model['sensor'].id} should not occur more than once in the flex-model"
                )
            if sensor.generic_asset not in [asset] + asset.offspring:
                raise FMValidationError(
                    f"Sensor {sensor_flex_model['sensor'].id} does not belong to asset {asset.id} (or to one of its offspring)"
                )
            sensors.append(sensor)
        return data


class ScheduleSignConvention:
    """Named constants for the three sign-convention modes of the get_schedule endpoint.

    :cvar CONSUMPTION_POSITIVE: Always return schedules with consumption as positive values
                                and production as negative values.  This is the default and
                                matches the view a *consumer* has of their device.
    :cvar PRODUCTION_POSITIVE: Always return schedules with production as positive values
                               and consumption as negative values.  This matches the view a
                               *producer* (or generator) has of their device.
    :cvar WYSIWYG: Return the raw values from the database without any sign inversion,
                   regardless of the sensor's ``consumption_is_positive`` attribute.
                   Useful when you want to see exactly what was stored.
    """

    CONSUMPTION_POSITIVE = "consumption-positive"
    PRODUCTION_POSITIVE = "production-positive"
    WYSIWYG = "wysiwyg"

    ALL = (CONSUMPTION_POSITIVE, PRODUCTION_POSITIVE, WYSIWYG)


class GetScheduleSchema(Schema):
    sensor = SensorIdField(required=True, data_key="id")
    job_id = fields.Str(required=True, data_key="uuid")
    duration = DurationField(load_default=timedelta(hours=6))
    unit = UnitField(load_default=None)
    sign_convention = fields.Str(
        data_key="sign-convention",
        load_default=ScheduleSignConvention.CONSUMPTION_POSITIVE,
        validate=validate.OneOf(ScheduleSignConvention.ALL),
        metadata=dict(
            description=(
                "Controls the sign convention applied to schedule values in the response. "
                f"``{ScheduleSignConvention.CONSUMPTION_POSITIVE}`` (default): consumption is always returned as positive values "
                f"and production as negative values. "
                f"``{ScheduleSignConvention.PRODUCTION_POSITIVE}``: production is always returned as positive values "
                f"and consumption as negative values. "
                f"``{ScheduleSignConvention.WYSIWYG}``: returns values with the same sign as database values and as seen in the UI charts, "
                "without adjusting their sign for the sensor's ``consumption_is_positive`` attribute."
            ),
            example=ScheduleSignConvention.CONSUMPTION_POSITIVE,
        ),
    )

    @post_load
    def finalize_unit_and_duration(self, data, **kwargs):
        sensor = data["sensor"]
        unit = data.get("unit")

        if unit is None:
            data["unit"] = sensor.unit
        elif unit != sensor.unit and not units_are_convertible(
            sensor.unit,
            unit,
            duration_known=True if sensor.event_resolution != timedelta(0) else False,
        ):
            raise ValidationError(
                f"Incompatible units: {sensor.unit} cannot be converted to {unit}.",
                field_name="unit",
            )

        duration = data["duration"]

        data["duration"] = DurationField.ground_from(
            duration,
            data.get("start", data.get("datetime")),
        )

        return data
