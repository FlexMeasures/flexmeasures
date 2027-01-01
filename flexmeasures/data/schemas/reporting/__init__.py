from marshmallow import Schema, fields, validate

from flexmeasures.data.schemas.sources import DataSourceIdField
from flexmeasures.data.schemas.account import AccountIdOrListField

from flexmeasures.data.schemas import (
    AwareDateTimeField,
    DurationField,
    ResolutionField,
)
from flexmeasures.data.schemas.io import Input, Output
from flexmeasures.data.schemas.utils import SupportsLegacyFieldAliases


class ReporterConfigSchema(Schema):
    """
    This schema is used to validate Reporter class configurations (config).
    Inherit from this class to extend this schema with your own parameters.
    """

    pass


class ReporterParametersSchema(SupportsLegacyFieldAliases, Schema):
    """
    This schema is used to validate the parameters to the method `compute` of the Reporter class.
    Inherit from this class to extend this schema with your own parameters.

    Multiword fields are spelled in kebab-case, such as `check-output-resolution`.
    Their snake_case spelling, such as `check_output_resolution`, is still accepted, so that existing reports keep working,
    but a field given in both spellings is refused.
    """

    refuse_both_spellings = True

    # The snake_case spelling of each multiword field these parameters had up to v1.1, which was the only spelling then,
    # and "belief_time", the name report parameters used for "prior" up to v1.0.
    # Fields added later are spelled in kebab-case only.
    # A subclass adding a field of its own extends this dict, rather than replacing it.
    legacy_field_aliases = {
        "belief_time": "prior",
        "check_output_resolution": "check-output-resolution",
        "belief_horizon": "belief-horizon",
    }

    input = fields.List(
        fields.Nested(Input()),
        required=True,
        validate=validate.Length(min=1),
    )

    output = fields.List(
        fields.Nested(Output()), required=True, validate=validate.Length(min=1)
    )

    start = AwareDateTimeField(required=True)
    end = AwareDateTimeField(required=True)

    resolution = ResolutionField(required=False)
    belief_time = AwareDateTimeField(required=False, data_key="prior")
    check_output_resolution = fields.Bool(
        required=False, data_key="check-output-resolution"
    )
    belief_horizon = DurationField(required=False, data_key="belief-horizon")


class ReportTriggerSchema(Schema):
    """Validate the request envelope for a one-off reporting job.

    The selected reporter subsequently validates ``config`` and ``parameters``
    with its concrete configuration and parameter schemas.
    """

    reporter = fields.Str(required=True)
    config = fields.Dict(keys=fields.Str(), load_default=dict)
    parameters = fields.Dict(keys=fields.Str(), required=True)


class BeliefsSearchConfigSchema(Schema):
    """
    This schema implements the required fields to perform a TimedBeliefs search
    using the method flexmeasures.data.models.time_series:Sensor.search_beliefs
    """

    event_starts_after = AwareDateTimeField()
    event_ends_before = AwareDateTimeField()

    beliefs_before = AwareDateTimeField()
    beliefs_after = AwareDateTimeField()

    horizons_at_least = DurationField()
    horizons_at_most = DurationField()

    source = DataSourceIdField()
    source_account_ids = AccountIdOrListField()

    source_types = fields.List(fields.Str())
    exclude_source_types = fields.List(fields.Str())
    most_recent_beliefs_only = fields.Boolean()
    most_recent_events_only = fields.Boolean()

    one_deterministic_belief_per_event = fields.Boolean()
    one_deterministic_belief_per_event_per_source = fields.Boolean()
    resolution = ResolutionField()
    sum_multiple = fields.Boolean()


class StatusSchema(Schema):
    max_staleness = DurationField(required=True)
    max_future_staleness = DurationField(required=True)

    staleness_search = fields.Nested(BeliefsSearchConfigSchema(), required=True)
