"""How an error is described in an automation's status message, such as why its sensors could not be determined."""

import pytest
from marshmallow import ValidationError

from flexmeasures.data.services.automations import describe_automation_error


@pytest.mark.parametrize(
    "messages, expected",
    [
        (
            {"past-regressors": {0: ["No sensor found with ID 10."]}},
            "past-regressors[0]: No sensor found with ID 10.",
        ),
        (
            {
                "sensor": ["Not a valid integer."],
                "flex-model": {"soc-max": ["Missing data for required field."]},
            },
            "sensor: Not a valid integer.; flex-model.soc-max: Missing data for required field.",
        ),
        (
            {"_schema": ["Either start or start-offset is required."]},
            "Either start or start-offset is required.",
        ),
        ("Not a valid duration.", "Not a valid duration."),
    ],
)
def test_a_validation_error_is_described_by_field_path(messages, expected):
    assert describe_automation_error(ValidationError(messages)) == expected


def test_any_other_error_is_described_by_its_own_message():
    assert describe_automation_error(ValueError("no price")) == "no price"
