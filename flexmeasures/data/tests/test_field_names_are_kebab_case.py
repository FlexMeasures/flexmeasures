"""Tests that the fields users write, in report templates and in data generator schemas, are named in kebab-case, as API fields are.

Data generators already have snake_case fields, which are listed below and kept working.
The list may only shrink: a new data generator, or a new field on an existing one, is named in kebab-case.
"""

from __future__ import annotations

from typing import Any, Iterator

from marshmallow import Schema, fields

from flexmeasures.data.services.report_templates import list_report_templates

# The snake_case fields data generators have today, as (schema class, field name).
# A shared schema, such as the reporters' Input, is listed once, whichever data generator uses it.
SNAKE_CASE_FIELDS = {
    ("AggregatorParametersSchema", "belief_horizon"),
    ("AggregatorParametersSchema", "check_output_resolution"),
    ("Input", "belief_time"),
    ("Input", "beliefs_after"),
    ("Input", "event_ends_before"),
    ("Input", "event_starts_after"),
    ("Input", "exclude_source_types"),
    ("Input", "horizons_at_least"),
    ("Input", "horizons_at_most"),
    ("Input", "most_recent_beliefs_only"),
    ("Input", "most_recent_events_only"),
    ("Input", "most_recent_only"),
    ("Input", "one_deterministic_belief_per_event"),
    ("Input", "one_deterministic_belief_per_event_per_source"),
    ("Input", "source_account_ids"),
    ("Input", "source_types"),
    ("Input", "sum_multiple"),
    ("Input", "use_latest_version_per_event"),
    ("Input", "user_source_ids"),
    ("PandasReporterConfigSchema", "required_input"),
    ("PandasReporterConfigSchema", "required_output"),
    ("PandasReporterParametersSchema", "belief_horizon"),
    ("PandasReporterParametersSchema", "check_output_resolution"),
    ("PandasReporterParametersSchema", "use_latest_version_only"),
    ("ProfitOrLossReporterConfigSchema", "consumption_price_sensor"),
    ("ProfitOrLossReporterConfigSchema", "loss_is_positive"),
    ("ProfitOrLossReporterConfigSchema", "production_price_sensor"),
    ("ProfitOrLossReporterParametersSchema", "belief_horizon"),
    ("ProfitOrLossReporterParametersSchema", "check_output_resolution"),
    ("Transformation", "df_input"),
    ("Transformation", "df_output"),
    ("Transformation", "skip_if_empty"),
}


# The form maps keyed by the path of a placeholder, such as config.consumption_price_sensor, rather than by field names.
FORM_MAPS_KEYED_BY_PATH = ("labels", "units", "dimensions")


def _keys(obj: Any, path: str = "") -> Iterator[tuple[str, str]]:
    """Each key in a nested structure of dicts and lists, with the path leading to it."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield f"{path}{key}", key
            yield from _keys(value, f"{path}{key}.")
    elif isinstance(obj, list):
        for index, value in enumerate(obj):
            yield from _keys(value, f"{path}[{index}].")


def _nested_schemas(field: fields.Field) -> list[Schema]:
    """The schemas a field holds, also inside a list or as the values of a dict."""
    if isinstance(field, fields.Nested):
        return [field.schema] if isinstance(field.schema, Schema) else []
    if isinstance(field, fields.List):
        return _nested_schemas(field.inner)
    if isinstance(field, fields.Dict) and field.value_field is not None:
        return _nested_schemas(field.value_field)
    return []


def _snake_case_fields(
    schema: Schema, seen: frozenset = frozenset()
) -> set[tuple[str, str]]:
    """The fields of a schema and of the schemas nested in it whose name, as loaded and dumped, has an underscore."""
    found = set()
    for name, field in schema.fields.items():
        key = field.data_key or name
        if "_" in key:
            found.add((type(schema).__name__, key))
        for nested in _nested_schemas(field):
            if type(nested) not in seen:
                found |= _snake_case_fields(nested, seen | {type(schema)})
    return found


def _defined_in_tests(cls: type) -> bool:
    """Whether a class comes from a test module or a conftest, rather than from FlexMeasures itself."""
    module_parts = cls.__module__.split(".")
    return "tests" in module_parts or module_parts[-1] == "conftest"


def test_report_templates_name_their_own_fields_in_kebab_case():
    """The form and parameters of each prepared template use kebab-case, except the existing snake_case fields of the reporters they fill in.

    The config keeps the reporter's own keys, such as ``required_input``, and is not checked here,
    and the keys of ``form.labels``, ``form.units`` and ``form.dimensions`` are paths into the config or parameters, not fields of their own,
    so only the names of these maps are checked, not their keys.
    """
    allowed = {field_name for _, field_name in SNAKE_CASE_FIELDS}
    snake_case = []
    for template in list_report_templates():
        form = {
            key: ({} if key in FORM_MAPS_KEYED_BY_PATH else value)
            for key, value in template.get("form", {}).items()
        }
        for section, content in (
            ("form", form),
            ("parameters", template.get("parameters", {})),
        ):
            for path, key in _keys(content):
                if "_" in str(key) and key not in allowed:
                    snake_case.append(f"{template['name']}: {section}.{path}")
    assert snake_case == [], "Name these template fields in kebab-case."


def test_data_generator_fields_are_kebab_case(app):
    """Every field of the config and parameters schemas of each data generator is named in kebab-case, by its data key, or else by its name.

    The snake_case fields listed in SNAKE_CASE_FIELDS are kept working; a field fixed or removed is to be taken off the list,
    so that it does not come back.
    """
    found = set()
    for data_generators in app.data_generators.values():
        for data_generator in data_generators.values():
            # Tests register data generators of their own on the shared app, such as a TestReporter, which are not FlexMeasures' own.
            if _defined_in_tests(data_generator):
                continue
            for schema in (
                data_generator._config_schema,
                data_generator._parameters_schema,
            ):
                if schema is not None:
                    found |= _snake_case_fields(schema, frozenset({type(schema)}))

    assert (
        sorted(found - SNAKE_CASE_FIELDS) == []
    ), "Name these new data generator fields in kebab-case."
    assert (
        sorted(SNAKE_CASE_FIELDS - found) == []
    ), "These fields are no longer snake_case: take them off SNAKE_CASE_FIELDS."
