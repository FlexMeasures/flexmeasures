import pytest

from datetime import datetime, timedelta

from pytz import utc

from flexmeasures.data.models.reporting.pandas_reporter import PandasReporter


def test_reporter(app, setup_dummy_data):
    s1, s2, s3, s4, report_sensor, daily_report_sensor = setup_dummy_data

    reporter_config = dict(
        required_input=[{"name": "sensor_1"}, {"name": "sensor_2"}],
        required_output=[{"name": "df_merge"}],
        transformations=[
            dict(
                df_input="sensor_1",
                df_output="sensor_1_source_1",
                method="xs",
                args=["@source_1"],
                kwargs=dict(level=2),
            ),
            dict(
                df_input="sensor_2",
                df_output="sensor_2_source_1",
                method="xs",
                args=["@source_1"],
                kwargs=dict(level=2),
            ),
            dict(
                df_output="df_merge",
                df_input="sensor_1_source_1",
                method="merge",
                args=["@sensor_2_source_1"],
                kwargs=dict(on="event_start", suffixes=("_sensor1", "_sensor2")),
            ),
            dict(method="resample", args=["2h"]),
            dict(method="mean"),
            dict(method="sum", kwargs=dict(axis=1)),
        ],
    )

    reporter = PandasReporter(config=reporter_config)

    start = datetime(2023, 4, 10, tzinfo=utc)
    end = datetime(2023, 4, 10, 10, tzinfo=utc)
    input = [dict(name="sensor_1", sensor=s1), dict(name="sensor_2", sensor=s2)]
    output = [dict(name="df_merge", sensor=report_sensor)]

    report1 = reporter.compute(start=start, end=end, input=input, output=output)
    result = report1[0]["data"]

    assert len(result) == 5
    assert str(result.event_starts[0]) == "2023-04-10 00:00:00+00:00"
    assert (
        result.sensor == report_sensor
    )  # check that the output sensor is effectively assigned.

    data_source_name = app.config.get("FLEXMEASURES_DEFAULT_DATASOURCE")
    data_source_type = "reporter"

    assert all(
        (source.name == data_source_name) and (source.type == data_source_type)
        for source in result.sources
    )  # check data source is assigned

    # check that calling compute with different parameters changes the result
    report2 = reporter.compute(
        start=datetime(2023, 4, 10, 3, tzinfo=utc), end=end, input=input, output=output
    )
    result2 = report2[0]["data"]

    assert len(result2) == 4
    assert str(result2.event_starts[0]) == "2023-04-10 02:00:00+00:00"


def test_reporter_repeated(setup_dummy_data):
    """check that calling compute doesn't change the result"""

    s1, s2, s3, s4, report_sensor, daily_report_sensor = setup_dummy_data

    reporter_config = dict(
        required_input=[{"name": "sensor_1"}, {"name": "sensor_2"}],
        required_output=[{"name": "df_merge"}],
        transformations=[
            dict(
                df_input="sensor_1",
                df_output="sensor_1_source_1",
                method="xs",
                args=["@source_1"],
                kwargs=dict(level=2),
            ),
            dict(
                df_input="sensor_2",
                df_output="sensor_2_source_1",
                method="xs",
                args=["@source_1"],
                kwargs=dict(level=2),
            ),
            dict(
                df_output="df_merge",
                df_input="sensor_1_source_1",
                method="merge",
                args=["@sensor_2_source_1"],
                kwargs=dict(on="event_start", suffixes=("_sensor1", "_sensor2")),
            ),
            dict(method="resample", args=["2h"]),
            dict(method="mean"),
            dict(method="sum", kwargs=dict(axis=1)),
        ],
    )

    parameters = dict(
        start="2023-04-10T00:00:00 00:00",
        end="2023-04-10T10:00:00 00:00",
        input=[
            dict(name="sensor_1", sensor=s1.id),
            dict(name="sensor_2", sensor=s2.id),
        ],
        output=[dict(name="df_merge", sensor=report_sensor.id)],
    )

    reporter = PandasReporter(config=reporter_config)

    report1 = reporter.compute(parameters=parameters)
    report2 = reporter.compute(parameters=parameters)

    assert all(report2[0]["data"].values == report1[0]["data"].values)


def test_reporter_empty(setup_dummy_data):
    """check that calling compute with missing data returns an empty report"""
    s1, s2, s3, s4, report_sensor, daily_report_sensor = setup_dummy_data

    config = dict(
        required_input=[{"name": "sensor_1"}, {"name": "sensor_2"}],
        required_output=[{"name": "sensor_r"}],
        transformations=[
            {
                "df_input": "sensor_1",
                "method": "add",
                "args": ["@sensor_2"],
                "df_output": "sensor_r",
            }
        ],
    )

    reporter = PandasReporter(config=config)

    def compute_period(
        start: datetime, duration: timedelta = timedelta(hours=10)
    ) -> list[dict]:
        return reporter.compute(
            start=start,
            end=start + duration,
            input=[
                dict(name="sensor_1", sensor=s1),
                dict(name="sensor_2", sensor=s2),
            ],
            output=[dict(name="sensor_r", sensor=report_sensor)],
        )

    # compute report on available data
    report = compute_period(start=datetime(2023, 4, 10, tzinfo=utc))
    assert not report[0]["data"].empty, "expected some output, given non-empty input"

    # compute report on date with no data available
    report = compute_period(start=datetime(2021, 4, 10, tzinfo=utc))
    assert report[0]["data"].empty, "expected empty output, given empty input"

    # compute report on date with partial data available (sensor_1 yes, sensor_2 no)
    report = compute_period(start=datetime(2023, 5, 11, tzinfo=utc))
    assert (
        not report[0]["data"].empty and report[0]["data"].isna().all().all()
    ), "expected NaN values"

    config["transformations"][0]["skip_if_empty"] = True
    # recompute report on date with partial data available (sensor_1 yes, sensor_2 no)
    reporter = PandasReporter(config=config)
    report = compute_period(start=datetime(2023, 5, 11, tzinfo=utc))
    assert not report[0]["data"].empty, "expected sensor_1 values"


def test_pandas_reporter_unit_conversion(app, setup_dummy_data):
    """
    Check that the unit conversion feature can handle the following cases:
        - kW -> kW
        - kW -> MW
        - kW -> MWh
        - kW -> W -> kW
    """
    s1, s2, s3, s4, report_sensor, daily_report_sensor = setup_dummy_data

    reporter_config = dict(
        required_input=[
            {"name": "sensor_4"},
            {"name": "sensor_4_kw"},
            {"name": "sensor_4_mw", "unit": "MW"},
            {"name": "sensor_4_mwh", "unit": "MWh"},
        ],
        required_output=[
            {"name": "sensor_4_kw"},
            {"name": "sensor_4_mw"},
            {"name": "sensor_4_mwh"},
            # Assume that the internal operations that produce sensor_4_output_w have "W"
            {"name": "sensor_4_output_w", "unit": "W"},
        ],
        transformations=[
            {"df_input": "sensor_4", "method": "copy", "df_output": "sensor_4_output_w"}
        ],
    )

    reporter = PandasReporter(config=reporter_config)

    start = datetime(2023, 1, 1, tzinfo=utc)
    end = datetime(2023, 1, 2, tzinfo=utc)
    input = [
        dict(name="sensor_4", sensor=s4),
        dict(name="sensor_4_kw", sensor=s4),
        dict(name="sensor_4_mw", sensor=s4),
        dict(name="sensor_4_mwh", sensor=s4),
    ]
    output = [
        dict(name="sensor_4_kw", sensor=s4),
        dict(name="sensor_4_mw", sensor=s4),
        dict(name="sensor_4_mwh", sensor=s4),
        dict(name="sensor_4_output_w", sensor=s4),
    ]

    report = reporter.compute(start=start, end=end, input=input, output=output)
    result_kw = report[0]["data"]
    result_mw = report[1]["data"]
    result_mwh = report[2]["data"]
    result_output_w = report[3]["data"]

    # MW = kW / 1000
    assert (result_mw.event_value.values == result_kw.event_value.values / 1000).all()

    # MWh = MW * 0.25 (resolution = 15 min)
    assert (result_mwh.event_value.values == result_mw.event_value.values * 0.25).all()

    # Input is in kW; the operations transform the data to produce values in W and it transforms the values to the output sensor unit (kW).
    # In summary, Input = 1 kW -(copy the values)-> 1 W -> 0.001 kW
    assert (
        result_output_w.event_value.values == result_kw.event_value.values * 0.001
    ).all()


def test_pandas_reporter_valid_range(app, setup_dummy_data):
    """
    Check that we can select a valid range of values, where values outside the range are dropped.

    A shorter approach with pd.eval is no longer possible: reporter configs may not evaluate expressions.
    """
    s1, s2, s3, s4, report_sensor, daily_report_sensor = setup_dummy_data

    range = [3, 7]

    transformations = [
        {
            "df_input": "any values",
            "method": "gt",
            "args": [range[0]],
            "df_output": "gt_value",
        },
        {
            "df_input": "any values",
            "method": "lt",
            "args": [range[1]],
            "df_output": "lt_value",
        },
        {
            "df_input": "any values",
            "method": "where",
            "args": ["@gt_value"],
            "df_output": "ranged values",
        },
        {
            # "df_input": "ranged values",  # redundant: defaults to previous df_output
            "method": "where",
            "args": ["@lt_value"],
            # "df_output": "ranged values",  # redundant: defaults to current df_input
        },
        {
            # "df_input": "ranged values",  # redundant: defaults to previous df_output
            "method": "dropna",
            # "df_output": "ranged values",  # redundant: defaults to current df_input
        },
    ]

    reporter_config = dict(
        required_input=[
            {"name": "any values"},
        ],
        required_output=[
            {"name": "ranged values"},
        ],
        transformations=transformations,
    )

    reporter = PandasReporter(config=reporter_config)

    start = datetime(2023, 4, 10, tzinfo=utc)
    end = datetime(2023, 4, 11, tzinfo=utc)
    input = [
        dict(name="any values", sensor=s1),
    ]
    output = [
        dict(name="ranged values", sensor=s1),
    ]

    report = reporter.compute(start=start, end=end, input=input, output=output)
    result = report[0]["data"]

    # Check that some values were originally outside the range
    original_values = s1.search_beliefs(
        event_starts_after=start,
        event_ends_before=end,
    )
    assert not (original_values.event_value.values > range[0]).all()
    assert not (original_values.event_value.values < range[-1]).all()

    # Check that all values are now inside the range
    assert (result.event_value.values > range[0]).all()
    assert (result.event_value.values < range[1]).all()


def _copy_reporter_with_droplevels() -> PandasReporter:
    return PandasReporter(
        config=dict(
            required_input=[{"name": "sensor_3"}],
            required_output=[{"name": "sensor_3_copy"}],
            transformations=[
                {"df_input": "sensor_3", "method": "copy", "df_output": "sensor_3_copy"}
            ],
            droplevels=True,
        )
    )


def test_pandas_reporter_droplevels_with_several_sources(app, setup_dummy_data):
    """Check that dropping levels keeps one belief per event where several sources report it.

    On 2023-04-24, sensor 3 moves from source 1 to source 2 at noon,
    and both sources report the noon event.
    Such an overlap happens when a job reporting on a rolling window gets a new data source.
    """
    s1, s2, s3, s4, report_sensor, daily_report_sensor = setup_dummy_data

    start = datetime(2023, 4, 24, tzinfo=utc)
    end = datetime(2023, 4, 25, tzinfo=utc)
    noon = datetime(2023, 4, 24, 12, tzinfo=utc)

    # Both sources believe the noon event at the same time, so the highest source id wins.
    noon_beliefs = s3.search_beliefs(
        event_starts_after=noon, event_ends_before=noon + timedelta(hours=1)
    )
    assert noon_beliefs.lineage.number_of_sources == 2
    expected_noon_value = noon_beliefs.xs(
        max(noon_beliefs.sources, key=lambda source: source.id), level="source"
    ).event_value.iloc[0]

    report = _copy_reporter_with_droplevels().compute(
        start=start,
        end=end,
        input=[dict(name="sensor_3", sensor=s3)],
        output=[dict(name="sensor_3_copy", sensor=report_sensor)],
    )
    result = report[0]["data"]

    assert len(result) == 24
    assert result.event_starts.is_unique
    assert (
        result.xs(noon, level="event_start").event_value.iloc[0] == expected_noon_value
    )


def test_pandas_reporter_droplevels_respects_input_override(app, setup_dummy_data):
    """Check that an input can still ask for all beliefs, and then trips the check on unique events."""
    s1, s2, s3, s4, report_sensor, daily_report_sensor = setup_dummy_data

    with pytest.raises(AssertionError, match="more than one row per event"):
        _copy_reporter_with_droplevels().compute(
            start=datetime(2023, 4, 24, tzinfo=utc),
            end=datetime(2023, 4, 25, tzinfo=utc),
            input=[
                dict(
                    name="sensor_3",
                    sensor=s3,
                    one_deterministic_belief_per_event=False,
                )
            ],
            output=[dict(name="sensor_3_copy", sensor=report_sensor)],
        )


def _compute_with_steps(sensor, report_sensor, steps: list[dict]):
    reporter = PandasReporter(
        config=dict(
            required_input=[{"name": "sensor_1"}],
            required_output=[{"name": "sensor_1"}],
            transformations=steps,
        )
    )
    return reporter.compute(
        start=datetime(2023, 4, 10, tzinfo=utc),
        end=datetime(2023, 4, 10, 10, tzinfo=utc),
        input=[dict(name="sensor_1", sensor=sensor)],
        output=[dict(name="sensor_1", sensor=report_sensor)],
    )


def test_pandas_reporter_reads_sensor_attributes(app, db, setup_dummy_data):
    """As in PR #1669: the sensor property and the get_attribute pseudo-method read a sensor's attribute."""
    s1, s2, s3, s4, report_sensor, daily_report_sensor = setup_dummy_data
    s1.attributes = {**s1.attributes, "capacity_in_mw": 2}
    db.session.flush()

    report = _compute_with_steps(
        s1,
        report_sensor,
        [
            dict(df_input="sensor_1", df_output="the_sensor", property="sensor"),
            dict(
                df_input="the_sensor",
                df_output="capacity",
                method="get_attribute",
                args=["capacity_in_mw"],
            ),
            dict(
                df_input="sensor_1",
                df_output="sensor_1",
                method="clip",
                kwargs=dict(upper="@capacity"),
            ),
        ],
    )
    assert report[0]["data"]["event_value"].max() <= 2


@pytest.mark.parametrize(
    "steps",
    [
        # A sensor (an ORM object) as an argument to a pandas method
        [
            dict(df_input="sensor_1", df_output="the_sensor", property="sensor"),
            dict(
                df_input="sensor_1",
                df_output="filled",
                method="fillna",
                args=["@the_sensor"],
            ),
        ],
        # A pandas method on something that is not a pandas object (here a string attribute)
        [
            dict(df_input="sensor_1", df_output="the_sensor", property="sensor"),
            dict(
                df_input="the_sensor",
                df_output="text",
                method="get_attribute",
                args=["some_text"],
            ),
            dict(
                df_input="text",
                df_output="changed_text",
                method="replace",
                args=["secret", "public"],
            ),
        ],
        # The asset property on a pandas object
        [dict(df_input="sensor_1", df_output="the_asset", property="generic_asset")],
    ],
)
def test_pandas_reporter_refuses_steps_on_other_objects(
    app, db, setup_dummy_data, steps
):
    """Transformations may only work on pandas objects (and read attributes of the sensor and its asset)."""
    s1, s2, s3, s4, report_sensor, daily_report_sensor = setup_dummy_data
    s1.attributes = {**s1.attributes, "some_text": "secret"}
    db.session.flush()

    with pytest.raises(ValueError, match="A transformation cannot"):
        _compute_with_steps(s1, report_sensor, steps)


@pytest.mark.parametrize(
    "method, function_names",
    [
        ("transform", "abs"),
        ("transform", ["abs"]),
        ("apply", "abs"),
        ("transform", {"event_value": "abs"}),
    ],
)
def test_pandas_reporter_calls_listed_methods_by_name(
    app, db, setup_dummy_data, method, function_names
):
    """apply, agg, aggregate and transform run when they name allowed methods."""
    s1, s2, s3, s4, report_sensor, daily_report_sensor = setup_dummy_data

    report = _compute_with_steps(
        s1,
        report_sensor,
        [
            dict(
                df_input="sensor_1",
                df_output="negated",
                method="mul",
                args=[-1],
            ),
            dict(
                df_input="negated",
                df_output="sensor_1",
                method=method,
                args=[function_names],
            ),
        ],
    )
    values = report[0]["data"].to_numpy()
    assert values.size > 0
    assert (values >= 0).all()


# This test passes a method keyword on purpose, which pandas 3.1 deprecates for reindex_like
@pytest.mark.filterwarnings("ignore:the 'method' keyword is deprecated")
def test_pandas_reporter_costs_energy_at_a_coarser_price(app, db, setup_dummy_data):
    """A 2-hourly price, forward-filled with reindex_like onto hourly energy values, gives an hourly cost.

    Each hour of the 2-hour price block costs that block's price, which is what forward-filling a price means.
    Runs reindex_like with a method keyword through compute, so through the run-time check as well as the schema.
    """
    s1, s2, s3, s4, report_sensor, daily_report_sensor = setup_dummy_data

    def event_values(name: str) -> list[dict]:
        """Keep the beliefs of source 1 only, indexed by event_start."""
        return [
            dict(
                df_input=name,
                df_output=name,
                method="xs",
                args=["@source_1"],
                kwargs={"level": "source"},
            ),
            dict(
                df_input=name,
                df_output=name,
                method="droplevel",
                args=[["belief_time", "cumulative_probability"]],
            ),
            dict(df_input=name, df_output=name, method="sum", kwargs={"axis": 1}),
        ]

    reporter = PandasReporter(
        config=dict(
            required_input=[{"name": "price"}, {"name": "energy"}],
            required_output=[{"name": "cost"}],
            transformations=[
                *event_values("price"),
                *event_values("energy"),
                # an hourly price made 2-hourly: the average price of each 2-hour block
                dict(
                    df_input="price", df_output="price", method="resample", args=["2h"]
                ),
                dict(df_input="price", df_output="price", method="mean"),
                dict(
                    df_input="price",
                    df_output="price",
                    method="reindex_like",
                    args=["@energy"],
                    kwargs={"method": "ffill"},
                ),
                dict(
                    df_input="price", df_output="cost", method="mul", args=["@energy"]
                ),
            ],
        )
    )
    report = reporter.compute(
        start=datetime(2023, 4, 10, tzinfo=utc),
        end=datetime(2023, 4, 10, 10, tzinfo=utc),
        input=[dict(name="price", sensor=s1), dict(name="energy", sensor=s2)],
        output=[dict(name="cost", sensor=report_sensor)],
    )
    cost = report[0]["data"].values.ravel()

    # Source 1 has the value t at hour t (t = 0 ... 9) on both sensors, so the price of the block
    # starting at hour 2k is 2k + 0.5, and the cost at hour t is that price times t.
    assert list(cost) == [(t // 2 * 2 + 0.5) * t for t in range(10)]
