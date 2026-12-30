from flexmeasures.data.schemas.reporting.pandas_reporter import (
    PandasReporterConfigSchema,
    PandasReporterParametersSchema,
)
from flexmeasures.data.schemas.reporting.profit import (
    ProfitOrLossReporterConfigSchema,
    ProfitOrLossReporterParametersSchema,
)
from flexmeasures.data.schemas.reporting.aggregation import (
    AggregatorParametersSchema,
)
from flexmeasures.data.schemas.reporting import BeliefsSearchConfigSchema
from marshmallow.exceptions import ValidationError

import pytest


@pytest.mark.parametrize(
    "config, is_valid",
    [
        (
            {  # this checks that the final_df_output dataframe is actually generated at some point of the processing pipeline
                "required_input": [{"name": "sensor_1"}],
                "required_output": [{"name": "final_output"}],
                "transformations": [
                    {
                        "df_output": "final_output",
                        "df_input": "sensor_1",
                        "method": "copy",
                    }
                ],
            },
            True,
        ),
        (
            {  # this checks that chaining works, applying the method copy on the previous dataframe
                "required_input": [{"name": "sensor_1"}],
                "required_output": [{"name": "final_output"}],
                "transformations": [
                    {"df_output": "output1", "df_input": "sensor_1", "method": "copy"},
                    {"method": "copy"},
                    {"df_output": "final_output", "method": "copy"},
                ],
            },
            True,
        ),
        (
            {  # this checks that resample cannot be the last method being applied
                "required_input": [{"name": "sensor_1"}, {"name": "sensor_2"}],
                "required_output": [{"name": "final_output"}],
                "transformations": [
                    {"df_output": "output1", "df_input": "sensor_1", "method": "copy"},
                    {"method": "copy"},
                    {"df_output": "final_output", "method": "resample", "args": ["1h"]},
                ],
            },
            False,
        ),
        (
            {  # this checks that resample cannot be the last method being applied
                "required_input": [{"name": "sensor_1"}, {"name": "sensor_2"}],
                "required_output": [{"name": "final_output"}],
                "transformations": [
                    {"df_output": "output1", "df_input": "sensor_1", "method": "copy"},
                    {"method": "copy"},
                    {"df_output": "final_output", "method": "resample", "args": ["1h"]},
                    {"method": "asfreq"},
                ],
            },
            True,
        ),
    ],
)
def test_pandas_reporter_config_schema(config, is_valid, db, app, setup_dummy_sensors):

    schema = PandasReporterConfigSchema()

    if is_valid:
        schema.load(config)
    else:
        with pytest.raises(ValidationError):
            schema.load(config)


@pytest.mark.parametrize(
    "parameters, is_valid",
    [
        (
            {
                "input": [
                    {
                        "name": "sensor_1_df",
                        "sensor": 1,
                    }  # we're describing how the named variables should be constructed, by defining search filters on the sensor data, rather than on the sensor
                ],
                "output": [
                    {"name": "df2", "sensor": 2}
                ],  # sensor to save the output to
                "start": "2023-06-06T00:00:00+02:00",
                "end": "2023-06-06T00:00:00+02:00",
            },
            True,
        ),
        (  # missing start and end
            {
                "input": [{"name": "sensor_1_df", "sensor": 1}],
                "output": [{"name": "df2", "sensor": 2}],
            },
            False,
        ),
        (
            {
                "input": [
                    {
                        "name": "sensor_1_df",
                        "sensor": 1,
                        "event-starts-after": "2023-06-07T00:00:00+02:00",
                        "event-ends-before": "2023-06-07T00:00:00+02:00",
                    }
                ],
                "output": [
                    {"name": "df2", "sensor": 2}
                ],  # sensor to save the output to
            },
            True,
        ),
        (  # the snake_case spelling, accepted up to v1.1, still works
            {
                "input": [
                    {
                        "name": "sensor_1_df",
                        "sensor": 1,
                        "event_starts_after": "2023-06-07T00:00:00+02:00",
                        "event_ends_before": "2023-06-07T00:00:00+02:00",
                    }
                ],
                "output": [
                    {"name": "df2", "sensor": 2}
                ],  # sensor to save the output to
            },
            True,
        ),
    ],
)
def test_pandas_reporter_parameters_schema(
    parameters, is_valid, db, app, setup_dummy_sensors
):

    schema = PandasReporterParametersSchema()

    if is_valid:
        schema.load(parameters)
    else:
        with pytest.raises(ValidationError):
            schema.load(parameters)


@pytest.mark.parametrize(
    "config, is_valid",
    [
        (  # missing start and end
            {
                "consumption_price_sensor": 2,
                "production_price_sensor": 2,
            },
            True,
        ),
        (
            {
                "consumption_price_sensor": 2,
            },
            True,
        ),
        (
            {
                "production_price_sensor": 2,
            },
            True,
        ),
        (
            {},
            False,
        ),
    ],
)
def test_profit_reporter_config_schema(config, is_valid, db, app, setup_dummy_sensors):
    schema = ProfitOrLossReporterConfigSchema()

    if is_valid:
        schema.load(config)
    else:
        with pytest.raises(ValidationError):
            schema.load(config)


start = "2023-01-01T00:00:00+01:00"
end = "2023-01-02T00:00:00+01:00"


@pytest.mark.parametrize(
    "parameters, is_valid",
    [
        (
            {
                "input": [{"sensor": 1}],  # unit: MWh
                "output": [{"sensor": 3}],  # unit : EUR
                "start": start,
                "end": end,
            },
            True,
        ),
        (
            {
                "input": [{"sensor": 4}],  # unit: MW
                "output": [{"sensor": 3}],  # unit : EUR
                "start": start,
                "end": end,
            },
            True,
        ),
        (  # missing required input
            {
                "output": [{"sensor": 3}],
                "start": start,
                "end": end,
            },
            False,
        ),
        (  # missing required output
            {
                "input": [{"sensor": 4}],
                "start": start,
                "end": end,
            },
            False,
        ),
        (  # wrong output unit
            {
                "input": [{"sensor": 4}],  # unit: MW
                "output": [{"sensor": 4}],  # unit : MW
                "start": start,
                "end": end,
            },
            False,
        ),
        (  # wrong input unit
            {
                "input": [{"sensor": 3}],  # unit: EUR
                "output": [{"sensor": 3}],  # unit : EUR
                "start": start,
                "end": end,
            },
            False,
        ),
    ],
)
def test_profit_reporter_parameters_schema(
    parameters, is_valid, db, app, setup_dummy_sensors
):
    schema = ProfitOrLossReporterParametersSchema()

    if is_valid:
        schema.load(parameters)
    else:
        with pytest.raises(ValidationError):
            schema.load(parameters)


def test_specialized_reporter_schemas_preserve_required_dataflow_fields(
    db, app, setup_dummy_sensors
):
    """Overridden input/output fields remain required by the reporter contract.

    The AggregatorReporter is the exception, and deliberately so: a report over a device group takes both
    the sensors to aggregate and the sensor to record on from the flex-config, so its schema accepts
    parameters naming neither, and the reporter itself says what is missing when it can find neither
    there (see test_aggregator.py). What the schema still holds it to is recording on at most one sensor.
    """
    AggregatorParametersSchema().load(
        {
            "input": [{"sensor": 1}],
            "start": start,
            "end": end,
        }
    )
    with pytest.raises(ValidationError) as too_many_outputs:
        AggregatorParametersSchema().load(
            {
                "output": [{"sensor": 1}, {"sensor": 3}],
                "start": start,
                "end": end,
            }
        )
    assert "output" in too_many_outputs.value.messages

    with pytest.raises(ValidationError) as profit_error:
        ProfitOrLossReporterParametersSchema().load(
            {
                "output": [{"sensor": 3}],
                "start": start,
                "end": end,
            }
        )
    assert "input" in profit_error.value.messages


@pytest.mark.parametrize(
    "make_config, is_valid",
    [
        (
            lambda p, s: {"source_account_ids": p},
            True,
        ),
        (
            lambda p, s: {"source_account_ids": [p]},
            True,
        ),
        (
            lambda p, s: {"source_account_ids": [p, s]},
            True,
        ),
        (
            lambda p, s: {"source_account_ids": []},
            False,
        ),
        (
            lambda p, s: {"source_account_ids": "not-a-list"},
            False,
        ),
        (
            lambda p, s: {"source_account_ids": ["a", "b"]},
            False,
        ),
    ],
    ids=[
        "single-int",
        "single-item-list",
        "multi-item-list",
        "empty-list",
        "string",
        "list-of-strings",
    ],
)
def test_beliefs_search_config_schema_source_account_ids(
    make_config, is_valid, db, app, setup_accounts
):
    """Check that BeliefsSearchConfigSchema accepts source_account_ids as a single int or list of ints,
    rejects empty lists and non-integer values, and validates accounts exist in the DB.
    """
    prosumer_id = setup_accounts["Prosumer"].id
    supplier_id = setup_accounts["Supplier"].id
    config = make_config(prosumer_id, supplier_id)
    schema = BeliefsSearchConfigSchema()
    if is_valid:
        result = schema.load(config)
        assert isinstance(result["source_account_ids"], list)
        assert len(result["source_account_ids"]) >= 1
    else:
        with pytest.raises(ValidationError):
            schema.load(config)


@pytest.mark.parametrize("belief_time_key", ["prior", "belief_time"])
def test_report_parameters_name_their_belief_time_prior(
    belief_time_key, db, app, setup_dummy_sensors
):
    """Report parameters name their belief time "prior", as schedule and forecast parameters do.

    The name "belief_time", which report parameters used up to v1.0, is still accepted.
    """
    from flexmeasures.data.schemas.reporting import ReporterParametersSchema

    sensor = setup_dummy_sensors[0]
    parameters = {
        "input": [{"sensor": sensor.id}],
        "output": [{"sensor": sensor.id}],
        "start": "2023-04-10T00:00:00+00:00",
        "end": "2023-04-11T00:00:00+00:00",
        belief_time_key: "2023-04-11T06:00:00+00:00",
    }
    schema = ReporterParametersSchema()
    loaded = schema.load(parameters)
    assert loaded["belief_time"].isoformat() == "2023-04-11T06:00:00+00:00"
    dumped = schema.dump(loaded)
    assert "prior" in dumped and "belief_time" not in dumped


def test_report_parameters_refuse_prior_given_as_belief_time_too(
    db, app, setup_dummy_sensors
):
    """Given both names, the parameters are refused, as for any field given in both spellings."""
    from flexmeasures.data.schemas.reporting import ReporterParametersSchema

    sensor = setup_dummy_sensors[0]
    with pytest.raises(ValidationError) as e:
        ReporterParametersSchema().load(
            {
                "input": [{"sensor": sensor.id}],
                "output": [{"sensor": sensor.id}],
                "start": "2023-04-10T00:00:00+00:00",
                "end": "2023-04-11T00:00:00+00:00",
                "belief_time": "2023-04-11T06:00:00+00:00",
                "prior": "2023-04-12T06:00:00+00:00",
            }
        )
    assert e.value.messages == {
        "prior": ["Given as both 'prior' and 'belief_time'. Use only 'prior'."]
    }


def test_a_new_run_replaces_a_parameter_stored_in_its_legacy_spelling(
    db, app, setup_dummy_sensors
):
    """A data generator merges the parameters of a new run into those it loaded for its previous run, whichever spelling either uses."""
    from flexmeasures.data.models.reporting import Reporter

    class EchoReporter(Reporter):
        def _compute_report(self, **kwargs):
            self.computed_with = kwargs
            return []

    sensor = setup_dummy_sensors[0]
    reporter = EchoReporter()
    # as stored by a previous run, in the spelling of v1.1
    reporter._parameters = {
        "input": [{"sensor": sensor.id}],
        "output": [{"sensor": sensor.id}],
        "start": "2023-04-10T00:00:00+00:00",
        "end": "2023-04-11T00:00:00+00:00",
        "belief_time": "2023-04-11T06:00:00+00:00",
        "belief_horizon": "PT1H",
    }
    reporter.compute(
        parameters={
            "prior": "2023-04-12T06:00:00+00:00",
            "belief-horizon": "PT2H",
        }
    )

    assert reporter.computed_with["belief_time"].isoformat() == (
        "2023-04-12T06:00:00+00:00"
    )
    assert reporter.computed_with["belief_horizon"].total_seconds() == 7200


# Each multiword field of a report's parameters, as spelled in kebab-case and in snake_case, the schemas having it, and a value for it.
PARAMETERS_IN_BOTH_SPELLINGS = [
    (
        "check-output-resolution",
        "check_output_resolution",
        False,
        (
            PandasReporterParametersSchema,
            ProfitOrLossReporterParametersSchema,
            AggregatorParametersSchema,
        ),
    ),
    (
        "belief-horizon",
        "belief_horizon",
        "PT1H",
        (
            PandasReporterParametersSchema,
            ProfitOrLossReporterParametersSchema,
            AggregatorParametersSchema,
        ),
    ),
    (
        "use-latest-version-only",
        "use_latest_version_only",
        True,
        (PandasReporterParametersSchema,),
    ),
]


@pytest.mark.parametrize(
    "kebab, snake, value, schema_class",
    [
        (kebab, snake, value, schema_class)
        for kebab, snake, value, schema_classes in PARAMETERS_IN_BOTH_SPELLINGS
        for schema_class in schema_classes
    ],
)
def test_report_parameters_load_both_spellings_alike_and_dump_kebab_case(
    kebab, snake, value, schema_class, db, app, setup_dummy_sensors
):
    energy_sensor, _, currency_sensor, _ = setup_dummy_sensors
    parameters = {
        "input": [{"name": "energy", "sensor": energy_sensor.id}],
        "output": [{"name": "output", "sensor": currency_sensor.id}],
        "start": "2023-04-10T00:00:00+00:00",
        "end": "2023-04-11T00:00:00+00:00",
    }
    schema = schema_class()

    from_kebab = schema.load({**parameters, kebab: value})
    from_snake = schema.load({**parameters, snake: value})

    assert from_kebab == from_snake
    assert snake in from_kebab
    dumped = schema.dump(from_kebab)
    assert kebab in dumped and snake not in dumped

    with pytest.raises(ValidationError) as e:
        schema.load({**parameters, kebab: value, snake: value})
    assert e.value.messages == {
        kebab: [f"Given as both '{kebab}' and '{snake}'. Use only '{kebab}'."]
    }


PANDAS_REPORTER_CONFIG = {
    "required-input": [{"name": "sensor_1"}],
    "required-output": [{"name": "final_output"}],
    "transformations": [
        {
            "df-input": "sensor_1",
            "df-output": "final_output",
            "method": "copy",
            "skip-if-empty": True,
        }
    ],
}


def _spelled_in_snake_case(config: dict) -> dict:
    """The same config, spelled with underscores."""
    if isinstance(config, dict):
        return {
            key.replace("-", "_"): _spelled_in_snake_case(value)
            for key, value in config.items()
        }
    if isinstance(config, list):
        return [_spelled_in_snake_case(value) for value in config]
    return config


def test_pandas_reporter_config_loads_both_spellings_alike_and_dumps_kebab_case(
    db, app
):
    schema = PandasReporterConfigSchema()

    from_kebab = schema.load(PANDAS_REPORTER_CONFIG)
    from_snake = schema.load(_spelled_in_snake_case(PANDAS_REPORTER_CONFIG))

    assert from_kebab == from_snake
    assert from_kebab["transformations"][0]["skip_if_empty"] is True
    assert schema.dump(from_kebab) == {**PANDAS_REPORTER_CONFIG, "droplevels": False}


@pytest.mark.parametrize(
    "config, messages",
    [
        (
            {**PANDAS_REPORTER_CONFIG, "required_input": [{"name": "sensor_1"}]},
            {
                "required-input": [
                    "Given as both 'required-input' and 'required_input'. Use only 'required-input'."
                ]
            },
        ),
        (
            {
                **PANDAS_REPORTER_CONFIG,
                "transformations": [
                    {**PANDAS_REPORTER_CONFIG["transformations"][0], "df_output": "x"}
                ],
            },
            {
                "transformations": {
                    0: {
                        "df-output": [
                            "Given as both 'df-output' and 'df_output'. Use only 'df-output'."
                        ]
                    }
                }
            },
        ),
    ],
    ids=["config", "transformation"],
)
def test_pandas_reporter_config_refuses_a_field_given_in_both_spellings(
    config, messages, db, app
):
    with pytest.raises(ValidationError) as e:
        PandasReporterConfigSchema().load(config)
    assert e.value.messages == messages


@pytest.mark.parametrize(
    "consumption_key, production_key",
    [
        ("consumption-price", "production-price"),
        ("consumption_price_sensor", "production_price_sensor"),
    ],
)
@pytest.mark.parametrize("as_reference", [True, False])
def test_profit_reporter_config_loads_each_spelling_alike_and_dumps_price_references(
    consumption_key, production_key, as_reference, db, app, setup_dummy_sensors
):
    """Each spelling of the price fields, holding a sensor reference or a bare sensor ID, loads alike, and is dumped as `consumption-price` holding a reference."""
    price_sensor = setup_dummy_sensors[1]
    config = {
        "consumption-price": {"sensor": price_sensor.id},
        "production-price": {"sensor": price_sensor.id},
        "loss-is-positive": True,
    }
    schema = ProfitOrLossReporterConfigSchema()
    price = {"sensor": price_sensor.id} if as_reference else price_sensor.id

    loaded = schema.load(
        {consumption_key: price, production_key: price, "loss_is_positive": True}
    )

    assert loaded == schema.load(config)
    assert loaded["consumption_price_sensor"].sensor == price_sensor
    assert schema.dump(loaded) == config


@pytest.mark.parametrize(
    "field", ["consumption-price-sensor", "production-price-sensor"]
)
@pytest.mark.parametrize("alone", [True, False])
def test_profit_reporter_config_refuses_the_price_sensor_spellings_no_release_had(
    field, alone, db, app, setup_dummy_sensors
):
    """`consumption-price-sensor` and `production-price-sensor` never were fields of this config in a release, so they are unknown fields, alone or next to a price."""
    price_sensor = setup_dummy_sensors[1]
    config = {} if alone else {"consumption-price": {"sensor": price_sensor.id}}
    with pytest.raises(ValidationError) as e:
        ProfitOrLossReporterConfigSchema().load({**config, field: price_sensor.id})
    assert e.value.messages[field] == ["Unknown field."]


@pytest.mark.parametrize(
    "extra, messages",
    [
        (
            {"loss_is_positive": False},
            {
                "loss-is-positive": [
                    "Given as both 'loss-is-positive' and 'loss_is_positive'. Use only 'loss-is-positive'."
                ]
            },
        ),
        (
            {"consumption_price_sensor": 2},
            {
                "consumption-price": [
                    "Given as both 'consumption-price' and 'consumption_price_sensor'. Use only 'consumption-price'."
                ]
            },
        ),
    ],
    ids=["loss-is-positive", "consumption-price"],
)
def test_profit_reporter_config_refuses_a_field_given_in_two_spellings(
    extra, messages, db, app, setup_dummy_sensors
):
    price_sensor = setup_dummy_sensors[1]
    config = {
        "consumption-price": {"sensor": price_sensor.id},
        "loss-is-positive": True,
    }
    with pytest.raises(ValidationError) as e:
        ProfitOrLossReporterConfigSchema().load({**config, **extra})
    assert e.value.messages == messages


def test_profit_reporter_price_reference_takes_source_filters(
    db, app, setup_dummy_sensors
):
    """A price reference takes the source filters of a sensor reference, and is dumped with the filters it sets only."""
    price_sensor = setup_dummy_sensors[1]
    schema = ProfitOrLossReporterConfigSchema()
    config = {
        "consumption-price": {
            "sensor": price_sensor.id,
            "source-types": ["market"],
            "exclude-source-types": ["forecaster"],
        },
        "production-price": {"sensor": price_sensor.id},
        "loss-is-positive": False,
    }

    loaded = schema.load(config)

    assert loaded["consumption_price_sensor"].source_types == ["market"]
    assert loaded["consumption_price_sensor"].exclude_source_types == ["forecaster"]
    assert loaded["production_price_sensor"].source_types is None
    assert schema.dump(loaded) == config


@pytest.mark.parametrize("key", ["source-type", "user-source-ids", "default", "lower"])
def test_profit_reporter_price_reference_refuses_a_key_it_does_not_know(
    key, db, app, setup_dummy_sensors
):
    """A price reference takes a sensor and source filters only, so not a misspelt filter, nor the fallback value or bounds other sensor references take."""
    price_sensor = setup_dummy_sensors[1]
    with pytest.raises(ValidationError) as e:
        ProfitOrLossReporterConfigSchema().load(
            {"consumption-price": {"sensor": price_sensor.id, key: ["market"]}}
        )
    assert f"A sensor reference does not take `{key}`" in str(e.value.messages)


@pytest.mark.parametrize(
    "reference, field, message",
    [
        ({"source-types": ["market"]}, "sensor", "Missing data for required field."),
        (
            {"sensor": 999999, "source-types": ["market"]},
            "sensor",
            "No sensor found with ID 999999.",
        ),
        ({"sensor": "PRICE", "source-types": "market"}, "source-types", "Not a valid"),
    ],
)
def test_profit_reporter_price_reference_is_refused_for_the_mistake_in_it(
    reference, field, message, db, app, setup_dummy_sensors
):
    """A mistake in a price reference that sets something valid, too, is refused for that mistake.

    The fields that did load used to reach the validator of the price's unit as a dict, which crashed on it.
    """
    reference = {
        key: setup_dummy_sensors[1].id if value == "PRICE" else value
        for key, value in reference.items()
    }
    with pytest.raises(ValidationError) as e:
        ProfitOrLossReporterConfigSchema().load({"consumption-price": reference})
    assert message in str(e.value.messages["consumption-price"][field])


@pytest.mark.parametrize(
    "criterion, value",
    [
        ("event-starts-after", "2023-04-10T00:00:00+00:00"),
        ("event_starts_after", "2023-04-10T00:00:00+00:00"),
        ("event-ends-before", "2023-04-11T00:00:00+00:00"),
        ("prior", "2023-04-10T12:00:00+00:00"),
        ("belief_time", "2023-04-10T12:00:00+00:00"),
        ("horizons-at-most", "PT1H"),
        ("horizons_at_most", "PT1H"),
        ("one-deterministic-belief-per-event", True),
    ],
)
def test_aggregator_refuses_an_input_naming_a_criterion_it_sets_itself(
    criterion, value, db, app, setup_dummy_sensors
):
    """The AggregatorReporter sets these search criteria itself, so an input naming one would pass it to the search twice."""
    sensor = setup_dummy_sensors[0]
    with pytest.raises(ValidationError) as e:
        AggregatorParametersSchema().load(
            {
                "input": [
                    {"sensor": sensor.id},
                    {"sensor": sensor.id, criterion: value},
                ],
                "output": [{"sensor": sensor.id}],
                "start": "2023-04-10T00:00:00+00:00",
                "end": "2023-04-11T00:00:00+00:00",
            }
        )
    (message,) = e.value.messages["input"][1]
    assert message.startswith(
        "The AggregatorReporter sets these search criteria itself, so an input cannot:"
    )
    kebab_case_criterion = {
        "event_starts_after": "event-starts-after",
        "belief_time": "prior",
        "horizons_at_most": "horizons-at-most",
    }.get(criterion, criterion)
    assert f"`{kebab_case_criterion}`" in message


def _single_transformation_config(transformation: dict) -> dict:
    return {
        "required_input": [{"name": "sensor_1"}],
        "required_output": [{"name": "final_output"}],
        "transformations": [
            {"df_input": "sensor_1", "df_output": "final_output", **transformation}
        ],
    }


@pytest.mark.parametrize(
    "transformation",
    [
        # File writes
        {"method": "to_csv", "args": ["/tmp/x.py"], "kwargs": {"index": False}},
        {"method": "to_pickle", "args": ["/tmp/x.pkl"]},
        {"method": "to_json", "args": ["/tmp/x.json"]},
        # Expression evaluation
        {"method": "eval", "args": ["event_value > 3"]},
        {"method": "query", "args": ["event_value > 3"]},
        # Methods that call another method or function named by a string
        {"method": "apply", "args": ["to_csv"]},
        {"method": "agg", "args": ["to_csv"]},
        {"method": "aggregate", "args": ["to_csv"]},
        {"method": "transform", "args": ["to_csv"]},
        {"method": "pipe", "args": ["to_csv"]},
        {"method": "pipe", "args": ["sum"]},
        # ... also when the name is hidden in a list, a dict or a keyword argument
        {"method": "agg", "args": [["min", "to_csv"]]},
        {"method": "agg", "args": [{"event_value": "to_pickle"}]},
        {"method": "agg", "args": [{"event_value": ["max", "eval"]}]},
        {"method": "transform", "kwargs": {"func": "to_json"}},
        {"method": "apply", "args": ["query"]},
        # ... or names one of these methods, a pseudo-method or no name at all
        {"method": "apply", "args": ["apply"]},
        {"method": "agg", "args": ["get_attribute"]},
        {"method": "agg", "args": [[1]]},
        {"method": "agg", "args": [None]},
        {"method": "agg"},
        {"method": "agg", "args": ["sum"], "kwargs": {"func": "max"}},
        # Attributes that are not data
        {"property": "to_csv"},
        {"property": "__class__"},
        {"property": "_data"},
        # Attributes that lead from the sensor or asset to other objects
        {"property": "owner"},
        {"property": "secrets"},
        {"property": "account"},
        {"property": "consultancy_account"},
        {"property": "users"},
        {"property": "attributes"},
    ],
)
def test_pandas_reporter_config_refuses_io_and_evaluation(
    transformation, db, app, setup_dummy_sensors
):
    """A reporter config is user input (report triggers and automations), so it may only name pure transformations, not file writes or expression evaluation."""
    with pytest.raises(ValidationError):
        PandasReporterConfigSchema().load(_single_transformation_config(transformation))


@pytest.mark.parametrize(
    "transformation",
    [
        {"method": "sum", "kwargs": {"axis": 1}},
        {"method": "where", "args": [True]},
        {"method": "shift", "kwargs": {"periods": -1}},
        # aligning one input to another, as in a count forward-filled onto a total's index
        {
            "method": "reindex_like",
            "args": ["@sensor_1"],
            "kwargs": {"method": "ffill"},
        },
        # a resampler method, as in resample("1h") followed by nearest()
        {"method": "nearest"},
        {"method": "get_attribute", "args": ["capacity_in_mw"]},
        # methods called by name, if those are allowed too
        {"method": "agg", "args": ["sum"]},
        {"method": "aggregate", "args": [["min", "max"]]},
        {"method": "agg", "args": [{"event_value": ["min", "max"]}]},
        {"method": "agg", "kwargs": {"func": {"event_value": "mean"}}},
        {"method": "apply", "args": ["abs"]},
        {"method": "transform", "args": ["cumsum"]},
        {"property": "index"},
        {"property": "sensor"},
        {"property": "generic_asset"},
    ],
)
def test_pandas_reporter_config_allows_pure_transformations(
    transformation, db, app, setup_dummy_sensors
):
    PandasReporterConfigSchema().load(_single_transformation_config(transformation))


INPUT_FIELDS_IN_BOTH_SPELLINGS = [
    ("event-starts-after", "event_starts_after", "2023-04-10T00:00:00+00:00"),
    ("event-ends-before", "event_ends_before", "2023-04-11T00:00:00+00:00"),
    ("prior", "belief_time", "2023-04-10T12:00:00+00:00"),
    ("beliefs-after", "beliefs_after", "2023-04-09T00:00:00+00:00"),
    ("horizons-at-least", "horizons_at_least", "PT1H"),
    ("horizons-at-most", "horizons_at_most", "PT2H"),
    ("source-types", "source_types", ["forecaster"]),
    ("exclude-source-types", "exclude_source_types", ["reporter"]),
    ("most-recent-beliefs-only", "most_recent_beliefs_only", False),
    ("most-recent-events-only", "most_recent_events_only", True),
    ("use-latest-version-per-event", "use_latest_version_per_event", False),
    (
        "one-deterministic-belief-per-event",
        "one_deterministic_belief_per_event",
        True,
    ),
    (
        "one-deterministic-belief-per-event-per-source",
        "one_deterministic_belief_per_event_per_source",
        True,
    ),
    ("most-recent-only", "most_recent_only", True),
    ("sum-multiple", "sum_multiple", False),
]


def test_input_accepts_the_snake_case_spelling_of_each_multiword_field_it_had_in_v1_1():
    """Each multiword field of a reporter's input up to v1.1 keeps its snake_case spelling, and is listed above, so that neither spelling can go missing."""
    from flexmeasures.data.schemas.io import Input

    multiword_fields_in_v1_1 = {
        "event_starts_after",
        "event_ends_before",
        "belief_time",
        "beliefs_after",
        "horizons_at_least",
        "horizons_at_most",
        "user_source_ids",
        "source_account_ids",
        "source_types",
        "exclude_source_types",
        "most_recent_beliefs_only",
        "most_recent_events_only",
        "use_latest_version_per_event",
        "one_deterministic_belief_per_event",
        "one_deterministic_belief_per_event_per_source",
        "most_recent_only",
        "sum_multiple",
    }
    assert set(Input.legacy_field_aliases) == multiword_fields_in_v1_1
    listed = {(kebab, snake) for kebab, snake, _ in INPUT_FIELDS_IN_BOTH_SPELLINGS} | {
        ("user-source-ids", "user_source_ids"),
        ("source-account", "source_account_ids"),
    }
    assert {
        (kebab, snake) for snake, kebab in Input.legacy_field_aliases.items()
    } == listed
    data_keys = {
        field.data_key or name for name, field in Input._declared_fields.items()
    }
    assert set(Input.legacy_field_aliases.values()) <= data_keys


def test_input_names_the_filters_as_report_parameters_and_sensor_references_do(
    db, app, setup_dummy_sensors, setup_accounts
):
    """The cut-off is called `prior` and the organisation filter `source-account`, as elsewhere."""
    from flexmeasures.data.schemas.io import Input

    loaded = Input().load(
        {
            "sensor": 1,
            "prior": "2023-04-10T12:00:00+00:00",
            "source-account": [setup_accounts["Prosumer"].id],
        }
    )
    assert "belief_time" in loaded and "source_account_ids" in loaded


@pytest.mark.parametrize(
    "kebab, snake, value",
    INPUT_FIELDS_IN_BOTH_SPELLINGS,
    ids=[kebab for kebab, _, _ in INPUT_FIELDS_IN_BOTH_SPELLINGS],
)
def test_input_loads_both_spellings_alike(
    kebab, snake, value, db, app, setup_dummy_sensors
):
    from flexmeasures.data.schemas.io import Input

    from_kebab = Input().load({"sensor": 1, kebab: value})
    from_snake = Input().load({"sensor": 1, snake: value})

    assert from_kebab == from_snake
    assert snake in from_kebab


def test_input_loads_source_references_in_both_spellings(
    db, app, setup_dummy_sensors, setup_sources, setup_accounts
):
    from flexmeasures.data.schemas.io import Input

    source_id = setup_sources["Seita"].id
    account_id = setup_accounts["Prosumer"].id
    from_kebab = Input().load(
        {
            "sensor": 1,
            "user-source-ids": [source_id],
            "source-account": [account_id],
        }
    )
    from_snake = Input().load(
        {
            "sensor": 1,
            "user_source_ids": [source_id],
            "source_account_ids": [account_id],
        }
    )

    assert from_kebab == from_snake
    assert from_kebab["user_source_ids"][0].id == source_id
    assert [account.id for account in from_kebab["source_account_ids"]] == [account_id]


@pytest.mark.parametrize(
    "schema_class, reporter_input",
    [
        (PandasReporterParametersSchema, {"name": "sensor_1_df", "sensor": 1}),
        (AggregatorParametersSchema, {"sensor": 1}),
    ],
    ids=["PandasReporter", "AggregatorReporter"],
)
def test_reporter_input_refuses_a_field_given_in_both_spellings(
    schema_class, reporter_input, db, app, setup_dummy_sensors
):
    parameters = {
        "input": [
            {"sensor": 2},
            {
                **reporter_input,
                "source-types": ["forecaster"],
                "source_types": ["scheduler"],
            },
        ],
        "output": [{"name": "df2", "sensor": 2}],
        "start": "2023-04-10T00:00:00+00:00",
        "end": "2023-04-11T00:00:00+00:00",
    }

    with pytest.raises(ValidationError) as e:
        schema_class().load(parameters)

    assert e.value.messages["input"] == {
        1: {
            "source-types": [
                "Given as both 'source-types' and 'source_types'. Use only 'source-types'."
            ]
        }
    }


def test_reporter_input_dumps_kebab_case_and_loads_it_back(
    db, app, setup_dummy_sensors
):
    """A reporter dumps its deserialized parameters and loads them again on each run, so the dump must be spelled the way the load reads it."""
    schema = PandasReporterParametersSchema()
    loaded = schema.load(
        {
            "input": [
                {
                    "name": "sensor_1_df",
                    "sensor": 1,
                    "source_types": ["forecaster"],
                    "most_recent_beliefs_only": False,
                }
            ],
            "output": [{"name": "df2", "sensor": 2}],
            "start": "2023-04-10T00:00:00+00:00",
            "end": "2023-04-11T00:00:00+00:00",
        }
    )

    dumped = schema.dump(loaded)

    assert dumped["input"][0]["source-types"] == ["forecaster"]
    assert dumped["input"][0]["most-recent-beliefs-only"] is False
    assert "source_types" not in dumped["input"][0]
    assert schema.load(dumped) == loaded
