"""Tests for describing and refusing the placeholders that report templates leave open."""

from __future__ import annotations

import pytest
from marshmallow import ValidationError

from flexmeasures.data.services.report_templates import (
    describe_placeholders,
    find_placeholders,
    get_report_template,
    list_report_templates,
    refuse_unfilled_placeholders,
)


def test_clipped_values_placeholders_are_told_apart_by_kind():
    """The bounds in the config take plain values, labelled by the template, and the input and output take sensors, each labelled by its name, in the same unit."""
    placeholders = describe_placeholders(get_report_template("clipped-values"))

    assert placeholders == [
        {
            "section": "config",
            "path": "transformations[0].kwargs.lower",
            "location": ["transformations", 0, "kwargs", "lower"],
            "kind": "value",
            "label": "Lowest valid value",
        },
        {
            "section": "config",
            "path": "transformations[0].kwargs.upper",
            "location": ["transformations", 0, "kwargs", "upper"],
            "kind": "value",
            "label": "Highest valid value",
        },
        {
            "section": "parameters",
            "path": "input[0].sensor",
            "location": ["input", 0, "sensor"],
            "kind": "sensor",
            "label": "Input sensor: measurements",
            "same-unit": True,
        },
        {
            "section": "parameters",
            "path": "output[0].sensor",
            "location": ["output", 0, "sensor"],
            "kind": "sensor",
            "label": "Output sensor: clipped",
            "same-unit": True,
        },
    ]


def test_sensor_placeholders_say_which_sensors_fit():
    """A template's form block narrows the sensors that fit each sensor placeholder, by a unit, a dimension or a group sharing a unit;
    ``[*]`` covers each index, also of an input a form adds, and a value placeholder gets none of these.
    """
    template = {
        "form": {
            "units": {"parameters.input[*].sensor": "kW"},
            "dimensions": {"config.price_sensor": "energy price"},
            "compatible-units": [
                "parameters.input[*].sensor",
                "parameters.output[0].sensor",
            ],
            "same-unit": ["config.bound"],
        },
        "config": {"price_sensor": "FILL_IN", "bound": "FILL_IN"},
        "parameters": {
            "input": [
                {"name": "a", "sensor": "FILL_IN"},
                {"name": "b", "sensor": "FILL_IN"},
            ],
            "output": [{"name": "c", "sensor": "FILL_IN"}],
        },
    }
    fitting = {
        f"{p['section']}.{p['path']}": {
            k: p[k]
            for k in ("unit", "dimension", "same-unit", "compatible-units")
            if k in p
        }
        for p in describe_placeholders(template)
    }

    assert fitting == {
        "config.price_sensor": {"dimension": "energy price"},
        "config.bound": {},
        "parameters.input[0].sensor": {"unit": "kW", "compatible-units": True},
        "parameters.input[1].sensor": {"unit": "kW", "compatible-units": True},
        "parameters.output[0].sensor": {"compatible-units": True},
    }


def test_a_sensor_in_the_config_is_a_sensor_placeholder():
    """The price sensor of the energy-costs template sits in the reporter config, in a sensor reference, and is labelled by the key of that reference."""
    placeholders = describe_placeholders(get_report_template("energy-costs"))

    assert {(p["section"], p["path"], p["kind"], p["label"]) for p in placeholders} == {
        ("config", "consumption-price.sensor", "sensor", "Consumption price sensor"),
        ("parameters", "input[0].sensor", "sensor", "Input sensor"),
        ("parameters", "output[0].sensor", "sensor", "Output sensor"),
    }


@pytest.mark.parametrize(
    "template", list_report_templates(), ids=lambda template: template["name"]
)
def test_every_placeholder_is_described_once(template):
    """Each template's placeholders are described exactly where `find_placeholders` finds them."""
    described = {(p["section"], p["path"]) for p in describe_placeholders(template)}
    found = {
        (section, path)
        for section in ("config", "parameters")
        for path in find_placeholders(template.get(section) or {})
    }
    assert described == found
    assert len(described) == len(describe_placeholders(template))


def test_unfilled_placeholders_are_refused_at_their_location():
    """Each unfilled placeholder gets a message at its own location in the report definition, as marshmallow nests its errors, saying what it takes."""
    template = get_report_template("clipped-values")
    parameters = dict(
        template["parameters"], input=[{"name": "measurements", "sensor": 1}]
    )

    with pytest.raises(ValidationError) as exc_info:
        refuse_unfilled_placeholders(template["config"], parameters)

    value_hint = "Replace the 'FILL_IN' template placeholder with your own value."
    assert exc_info.value.messages == {
        "config": {
            "transformations": {
                0: {"kwargs": {"lower": [value_hint], "upper": [value_hint]}}
            }
        },
        "parameters": {
            "output": {
                0: {
                    "sensor": [
                        "Replace the 'FILL_IN' template placeholder with a sensor ID."
                    ]
                }
            }
        },
    }


def test_a_filled_in_definition_is_not_refused():
    refuse_unfilled_placeholders(
        {"method": "sum"}, {"input": [{"sensor": 1}], "output": [{"sensor": 2}]}
    )
    refuse_unfilled_placeholders(None, None)


@pytest.mark.parametrize(
    "template", list_report_templates(), ids=lambda template: template["name"]
)
def test_every_placeholder_has_a_label_that_says_what_to_fill_in(template):
    """A placeholder passed as a method's first argument would otherwise be labelled by its index, such as "0"."""
    for placeholder in describe_placeholders(template):
        label = placeholder["label"]
        assert (
            not label.strip().isdigit()
        ), f"{placeholder['path']} is labelled {label!r}"


def test_a_template_can_name_a_placeholder_label():
    """The bounds of the valid-range template are passed to `ge` and `le`, so the template names them."""
    labels = [
        p["label"] for p in describe_placeholders(get_report_template("valid-range"))
    ]
    assert labels[:2] == ["Lowest valid value", "Highest valid value"]


def test_the_meter_template_asks_for_an_output_sensor_in_the_meter_s_unit():
    """The flow between meter readings is stored unconverted, so the form says which unit the output sensor needs."""
    labels = [
        p["label"]
        for p in describe_placeholders(get_report_template("meter-readings-to-flow"))
    ]
    assert (
        labels[-1] == "Output sensor: flow, in the meter's unit (such as kWh, not kW)"
    )


@pytest.mark.parametrize(
    "template", list_report_templates(), ids=lambda template: template["name"]
)
def test_every_template_has_a_short_summary_for_the_form(template):
    """The form shows the summary when hovering over a template, so it is there, and short enough to read at a glance."""
    summary = (template.get("form") or {}).get("summary")
    assert summary, f"{template['name']} has no form.summary"
    assert (
        len(summary) <= 90
    ), f"{template['name']}'s summary is {len(summary)} characters long"


def test_form_help_text_rides_along_on_the_placeholder():
    """A template's form.help text is carried on the placeholder, so the form can show it under the field;
    the explanatory comments in the template YAML are lost when the template is loaded (review of #2797, requested change 4).
    """
    placeholders = {
        p["path"]: p
        for p in describe_placeholders(get_report_template("self-consumption"))
    }
    assert "produced or consumed" in placeholders["input[0].sensor"]["help"]
    assert "dimensionless fraction" in placeholders["output[0].sensor"]["help"]
    # a template without form.help gains no help key, so its placeholder descriptions are unchanged
    assert all(
        "help" not in p
        for p in describe_placeholders(get_report_template("clipped-values"))
    )
