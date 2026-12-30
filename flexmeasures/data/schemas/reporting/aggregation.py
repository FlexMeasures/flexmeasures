from marshmallow import fields, validate, validates, validates_schema, ValidationError

from flexmeasures.data.schemas.reporting import (
    ReporterConfigSchema,
    ReporterParametersSchema,
)

from flexmeasures.data.schemas.io import Input, Output
from flexmeasures.data.schemas.scheduling.groups import GroupReferenceSchema


class MemberFilterSchema(ReporterConfigSchema):
    """Narrows a group down to some of its members.

    A group is a piece of shared equipment, so it holds everything behind that equipment.
    A filter picks a category out of it, such as every PV installation on a street.
    """

    asset_type = fields.Str(
        required=False,
        data_key="asset-type",
        metadata=dict(
            description="Keep only the members whose asset is of this type. The asset type says what a device is, which does not change when the way it is modelled changes.",
            examples=["solar", "battery"],
        ),
    )


class AggregatorConfigSchema(ReporterConfigSchema):
    """Schema for the AggregatorReporter configuration

    The sensors to aggregate come either from a device group of the flex-config, or from the `input` parameters.
    A group already says which devices sit behind one piece of equipment, which sensor records each of them,
    which sign means consumption or production, and where the group's aggregate belongs,
    so a report over a group needs no topology of its own.

    Example, aggregating the group on asset 2:
    .. code-block:: json
        {
            "group" : {"asset" : 2}
        }

    Example, aggregating only the PV installations of the group on asset 1:
    .. code-block:: json
        {
            "group" : {"asset" : 1},
            "members" : {"asset-type" : "solar"}
        }

    Example, aggregating sensors named in the parameters, which needs no group:
    .. code-block:: json
        {
            "method" : "sum",
            "weights" : {
                "pv" : 1.0,
                "consumption" : -1.0
            }
        }
    """

    method = fields.Str(required=False, dump_default="sum", load_default="sum")
    weights = fields.Dict(fields.Str(), fields.Float(), required=False)

    group = fields.Nested(
        GroupReferenceSchema,
        required=False,
        metadata=dict(
            description="The device group to aggregate, as the flex-model's `group` field references it. The group's own entry says where its aggregate is recorded.",
        ),
    )
    members = fields.Nested(
        MemberFilterSchema,
        required=False,
        metadata=dict(
            description="Narrows the group down to some of its members. Only meaningful together with `group`.",
        ),
    )

    resolved_members = fields.List(
        fields.Int(),
        required=False,
        data_key="resolved-members",
        # not dump-only, since the config saved on a data source, holding this field, is loaded again to run the report again
        metadata=dict(
            readOnly=True,
            description="Read-only: filled in by the reporter with the sensors the group resolved to, so that a report can be traced to the devices it aggregated, and a changed membership is recorded by a different data source. Anything given here is overwritten.",
        ),
    )

    resolved_shares = fields.List(
        fields.Float(),
        required=False,
        data_key="resolved-shares",
        # not dump-only, for the same reason as `resolved-members`
        metadata=dict(
            readOnly=True,
            description="Read-only: filled in by the reporter with the share of each of the `resolved-members` that counts towards the group, in the same order, only if some member does not count in full. Anything given here is overwritten.",
        ),
    )

    missing_members = fields.List(
        fields.Int(),
        required=False,
        data_key="missing-members",
        # not dump-only, for the same reason as `resolved-members`
        metadata=dict(
            readOnly=True,
            description="Read-only: filled in by the reporter, on the data source of an event that some of the group's sensors did not report, with those sensors."
            " The aggregate of such an event is recorded under a source of its own, so it can be told apart from a complete aggregate, which records no missing members."
            " Anything given here is overwritten.",
        ),
    )

    skip_missing = fields.Bool(
        required=False,
        # a config saved by a release candidate of v1.1 may hold null, which means the same
        allow_none=True,
        load_default=True,
        data_key="skip-missing",
        metadata=dict(
            description="Whether to aggregate whatever reported, leaving out the sensors that did not."
            " A report over a `group` then records an event that some members did not report under a data source naming them in its `missing-members`."
            " Set to false, an event is reported only when every sensor reported it.",
        ),
    )

    @validates_schema
    def check_members_needs_group(self, data: dict, **kwargs):
        if data.get("members") and not data.get("group"):
            raise ValidationError(
                "`members` filters the devices of a group, so it needs a `group` to filter.",
                field_name="members",
            )


# The search criteria the AggregatorReporter sets for each input itself, by their field name in an input,
# with the key an input spells it with and a hint at what to do instead.
CRITERIA_SET_BY_THE_AGGREGATOR = {
    "event_starts_after": ("event-starts-after", "set the report's `start` instead"),
    "event_ends_before": ("event-ends-before", "set the report's `end` instead"),
    "belief_time": ("prior", "set the report's `prior` instead"),
    "horizons_at_most": (
        "horizons-at-most",
        "set the report's `belief-horizon` instead",
    ),
    "one_deterministic_belief_per_event": (
        "one-deterministic-belief-per-event",
        "the aggregator always reads one belief per event",
    ),
}


class AggregatorParametersSchema(ReporterParametersSchema):
    """Schema for the AggregatorReporter parameters

    Both `input` and `output` are optional here, unlike in the base schema:
    a report over a device group takes its sensors, and the sensor it records on, from the flex-config.

    Example:
    .. code-block:: json
        {
            "input": [
                {
                    "name" : "pv",
                    "sensor": 1,
                    "source" : 1
                },
                {
                    "name" : "consumption",
                    "sensor": 1,
                    "source" : 2
                }
            ],
            "output": [
                {
                    "sensor": 3
                }
            ],
            "start" : "2023-01-01T00:00:00+00:00",
            "end" : "2023-01-03T00:00:00+00:00"
        }
    """

    # redefining input, because the sensors to aggregate can also come from a device group
    input = fields.List(
        fields.Nested(Input()),
        required=False,
        load_default=list,
    )

    # redefining output, because the sensor to record on can also come from the group's own entry,
    # and because this reporter records on exactly one sensor
    output = fields.List(
        fields.Nested(Output()),
        required=False,
        load_default=list,
        validate=validate.Length(max=1),
    )

    @validates("input")
    def refuse_criteria_the_aggregator_sets(self, value: list[dict], **kwargs):
        """Refuse an input naming a search criterion the aggregator sets itself, such as the event window.

        The aggregator would pass that criterion on to the search twice.
        """
        errors = {}
        for index, input_description in enumerate(value):
            refused = [
                f"`{key}` ({hint})"
                for field_name, (key, hint) in CRITERIA_SET_BY_THE_AGGREGATOR.items()
                if field_name in input_description
            ]
            if refused:
                errors[index] = [
                    f"The AggregatorReporter sets these search criteria itself, so an input cannot: {', '.join(refused)}."
                ]
        if errors:
            raise ValidationError(errors)
