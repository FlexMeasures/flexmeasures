from marshmallow import Schema, ValidationError, fields, validate
import pytest

from flexmeasures.data.schemas.io import Input
from flexmeasures.data.schemas.reporting import ReporterParametersSchema
from flexmeasures.data.services.reporting import create_reporting_job


class EmptyParametersSchema(Schema):
    pass


class ReporterWithoutDataflow:
    _parameters_schema = EmptyParametersSchema()
    _parameters = {}

    @property
    def data_source(self):
        raise AssertionError(
            "The data source was accessed before parameter validation."
        )


def test_create_reporting_job_validates_dataflow_before_accessing_source():
    reporter = ReporterWithoutDataflow()

    with pytest.raises(ValidationError) as exc_info:
        create_reporting_job(reporter)  # type: ignore[arg-type]

    assert set(exc_info.value.messages) == {"input", "output"}


class ParametersWithoutInputSchema(ReporterParametersSchema):
    """The parameters of a reporter that finds its own input, such as one reading a site's devices from its flex-config."""

    input = fields.List(
        fields.Nested(Input()), load_default=list, validate=validate.Length(max=0)
    )


class ReporterWithoutInput(ReporterWithoutDataflow):
    _parameters_schema = ParametersWithoutInputSchema()


def test_create_reporting_job_validates_dataflow_with_the_reporters_own_schema():
    """A reporter's own schema may do without input (#2915), while output is still required."""
    reporter = ReporterWithoutInput()

    with pytest.raises(ValidationError) as exc_info:
        create_reporting_job(reporter)  # type: ignore[arg-type]

    assert set(exc_info.value.messages) == {"output"}
