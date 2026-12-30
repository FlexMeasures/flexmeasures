from __future__ import annotations

from typing import Any
from datetime import datetime, timedelta
from copy import deepcopy, copy

from flask import current_app
from flexmeasures.utils.unit_utils import convert_units
import numpy as np
import timely_beliefs as tb
import pandas as pd
from timely_beliefs import NominalDuration
from flexmeasures.data.models.reporting import Reporter, read_input_beliefs
from flexmeasures.data.schemas.reporting.pandas_reporter import (
    DERIVE_SOURCE_TYPE_DEFAULT,
    PandasReporterConfigSchema,
    PandasReporterParametersSchema,
    pseudo_methods,
)
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.models.data_sources import DataSource
from pandas.core.groupby.groupby import BaseGroupBy
from pandas.core.window.rolling import BaseWindow
from flexmeasures.utils.time_utils import server_now, typical_length

# The objects whose methods (from the allow-list) and properties a transformation may use.
PANDAS_TYPES = (pd.Series, pd.DataFrame, pd.Index, BaseGroupBy, BaseWindow)


def _is_plain_value(value: Any) -> bool:
    """Whether a value is a plain JSON-like value, such as what get_attribute returns."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return True
    if isinstance(value, (list, tuple)):
        return all(_is_plain_value(v) for v in value)
    if isinstance(value, dict):
        return all(isinstance(k, str) and _is_plain_value(v) for k, v in value.items())
    return False


def check_transformation_step(
    obj: Any, method: str | None, prop: str | None, pseudo_methods: set[str]
) -> None:
    """Refuse a transformation step whose input is not a pandas object.

    The only exception is the sensor of a BeliefsDataFrame and its asset (reached with the `sensor` and
    `generic_asset` properties), on which only the pseudo-methods the host trusts (such as get_attribute)
    may be called, so that a transformation cannot walk on to other objects, such as an account.
    """
    if isinstance(obj, PANDAS_TYPES):
        if prop != "generic_asset":
            return
    elif isinstance(obj, Sensor):
        if prop == "generic_asset" or (method is not None and method in pseudo_methods):
            return
    elif isinstance(obj, GenericAsset):
        if method is not None and method in pseudo_methods:
            return
    raise ValueError(
        f"A transformation cannot {'call ' + method if method else 'read ' + str(prop)} on a {type(obj).__name__}."
    )


def check_transformation_argument(value: Any) -> None:
    """Refuse an @-argument that is not a pandas object, a data source (to select by) or a plain value."""
    if isinstance(value, (*PANDAS_TYPES, DataSource)) or _is_plain_value(value):
        return
    raise ValueError(
        f"A transformation cannot take a {type(value).__name__} as an argument."
    )


def _conversion_factors(
    bdf: tb.BeliefsDataFrame,
    from_unit: str,
    to_unit: str,
    event_resolution: timedelta | NominalDuration,
) -> float | np.ndarray:
    """What to multiply the values with, to convert their unit.

    This is one factor for all events, or a column with a factor per event if these do not all last equally long,
    such as days: 1 kW on average is 24 kWh over a day, but 23 kWh or 25 kWh over a day with a clock change.
    """
    if not isinstance(event_resolution, NominalDuration) or bdf.empty:
        return convert_units(1, from_unit, to_unit, typical_length(event_resolution))
    factors = convert_units(
        pd.Series(1.0, index=bdf.index.get_level_values("event_start")),
        from_unit,
        to_unit,
        event_resolution,
    )
    return factors.to_numpy().reshape(-1, 1)


class PandasReporter(Reporter):
    """This reporter applies a series of pandas methods on the beliefs it reads, and saves the frames they result in.

    A report is saved under a reporter-type source, unless its parameters say to take the type from its inputs, with `derive-source-type`:
    then any input read from a forecaster-type source makes the whole report a forecast, saved under a forecaster-type source,
    otherwise any input read from a scheduler-type source makes it a schedule, and otherwise it is a report (see `INHERITED_SOURCE_TYPES`).
    That is judged by the sources of the beliefs actually read, whatever the transformations make of them,
    as a report computed from a forecast is a prediction, and must not be taken for what actually happened, for instance by a forecaster training on it.

    Which events of an output are derived from forecasts can be told per event, too, by the config itself:
    an output naming a boolean frame in `source-type-from` saves the events where it is true under a forecaster-type source,
    and the others under the reporter-type source, whether or not `derive-source-type` is set.
    """

    __version__ = "1"
    __author__ = "Seita"

    _config_schema = PandasReporterConfigSchema()
    _parameters_schema = PandasReporterParametersSchema()

    input: list[str] = None
    transformations: list[dict[str, Any]] = None
    final_df_output: str = None

    data: dict[str, tb.BeliefsDataFrame | pd.DataFrame] = None

    #: The types of the sources of the beliefs the last report read, whatever its transformations made of them.
    _loaded_source_types: set[str] = None

    #: The key under which a result carries the source type of each of its beliefs, from `_compute_report` to `_assign_sensors_and_source`.
    _SOURCE_TYPES_KEY = "_source_types"

    def _get_input_target_unit(self, name: str) -> str | None:
        for required_input in self._config["required_input"]:
            if name in required_input.get("name"):
                return required_input.get("unit")
        return None

    def _get_output_target_unit(self, name: str) -> str | None:
        for required_output in self._config["required_output"]:
            if name in required_output.get("name"):
                return required_output.get("unit")
        return None

    def fetch_data(
        self,
        start: datetime,
        end: datetime,
        input: dict,
        resolution: timedelta | None = None,
        belief_time: datetime | None = None,
        use_latest_version_only: bool | None = None,  # deprecated
    ):
        """
        Fetches the timed_beliefs from the database
        """

        # todo: deprecate the 'use_latest_version_only' argument (announced v0.25.0)
        if use_latest_version_only is not None:
            current_app.logger.warning(
                """The `use_latest_version_only` argument to `PandasReporter.compute()` is deprecated. By default, data is sourced by the latest version of a data generator by default. You can still override this behaviour by calling `PandasReporter().compute(input=[dict(use_latest_version_per_event=False)])` instead."""
            )

        droplevels = self._config.get("droplevels", False)

        self.data = {}
        self._loaded_source_types = set()
        for input_search_parameters in input:
            _input_search_parameters = input_search_parameters.copy()

            if use_latest_version_only is not None:
                _input_search_parameters["use_latest_version_per_event"] = (
                    use_latest_version_only
                )

            sensor: Sensor = _input_search_parameters.pop("sensor", None)

            name = _input_search_parameters.pop("name", f"sensor_{sensor.id}")

            # using start / end instead of event_starts_after/event_ends_before when not defined
            event_starts_after = _input_search_parameters.pop(
                "event_starts_after", start
            )
            event_ends_before = _input_search_parameters.pop("event_ends_before", end)
            resolution = _input_search_parameters.pop("resolution", resolution)
            belief_time = _input_search_parameters.pop("belief_time", belief_time)
            source = _input_search_parameters.pop(
                "source", _input_search_parameters.pop("sources", None)
            )
            # Dropping the source level only leaves a usable frame if each event has a single belief,
            # so ask for that, unless this input decides for itself.
            _input_search_parameters.setdefault(
                "one_deterministic_belief_per_event", droplevels
            )

            bdf = read_input_beliefs(
                sensor,
                _input_search_parameters,
                event_starts_after=event_starts_after,
                event_ends_before=event_ends_before,
                resolution=resolution,
                beliefs_before=belief_time,
                source=source,
            )

            # store data source as local variable
            for source in bdf.sources.unique():
                self.data[f"source_{source.id}"] = source
                self._loaded_source_types.add(source.type)

            unit = self._get_input_target_unit(name)
            if unit is not None:
                bdf *= _conversion_factors(
                    bdf,
                    from_unit=sensor.unit,
                    to_unit=unit,
                    event_resolution=(
                        bdf.event_resolution
                        if not bdf.empty
                        else sensor.event_resolution
                    ),
                )
            if droplevels:
                # dropping belief_time, source and cumulative_probability columns
                bdf = bdf.droplevel([1, 2, 3])
                assert (
                    bdf.index.is_unique
                ), "BeliefDataframe has more than one row per event."

            # store BeliefsDataFrame as local variable
            self.data[name] = bdf

    def _compute(
        self, check_output_resolution: bool = True, as_job: bool = False, **kwargs
    ) -> list[dict[str, Any]] | dict[str, Any]:
        """Refuse a belief horizon for outputs that tell forecasts apart, before computing the report or queueing a job for it."""
        if kwargs.get("belief_horizon") is not None:
            self._refuse_belief_horizon_for_marked_outputs(kwargs["output"])
        return super()._compute(
            check_output_resolution=check_output_resolution, as_job=as_job, **kwargs
        )

    def _refuse_belief_horizon_for_marked_outputs(
        self, output: list[dict[str, Any]]
    ) -> None:
        """Refuse a belief horizon for outputs whose config says, in `source-type-from`, which events are derived from forecasts.

        The horizon would date a forecast and the report that later replaces it at the same time,
        so the forecast could keep being taken for the most recent belief.

        :raises ValueError: If any of the outputs names a frame in `source-type-from`.
        """
        for output_description in output:
            name = output_description["name"]
            marker = self._get_output_source_type_marker(name)
            if marker is not None:
                raise ValueError(
                    f"Output `{name}` takes its source types from `{marker}` (in `source-type-from`), which cannot be combined with a `belief-horizon`:"
                    " a forecast and the report that later replaces it would be recorded with the same belief time, so the forecast could keep being used."
                    " Leave out `belief-horizon`, so that each result is recorded with the time at which it was computed."
                )

    def _compute_report(self, **kwargs) -> list[dict[str, Any]]:
        """
        This method applies the transformations and outputs the dataframe
        defined in `final_df_output` field of the report_config.
        """

        # report configuration
        start: datetime = kwargs.get("start")
        end: datetime = kwargs.get("end")
        input: dict = kwargs.get("input")

        resolution: timedelta | None = kwargs.get("resolution", None)
        belief_time: datetime | None = kwargs.get("belief_time", None)
        belief_horizon: timedelta | None = kwargs.get("belief_horizon", None)
        output: list[dict[str, Any]] = kwargs.get("output")
        use_latest_version_only: bool | None = kwargs.get(
            "use_latest_version_only", None
        )

        # by default, use the minimum resolution among the input sensors
        if resolution is None:
            resolution = min(
                [i["sensor"].event_resolution for i in input], key=typical_length
            )

        # fetch sensor data
        self.fetch_data(
            start, end, input, resolution, belief_time, use_latest_version_only
        )

        if belief_time is None:
            belief_time = server_now()
        # apply pandas transformations to the dataframes in `self.data`
        self._apply_transformations()

        report_source_type = self._report_source_type(
            kwargs.get("derive_source_type", DERIVE_SOURCE_TYPE_DEFAULT)
        )
        with self._saving_as(report_source_type):
            return [
                self._output_result(
                    output_description,
                    report_source_type,
                    belief_time,
                    belief_horizon,
                )
                for output_description in output
            ]

    def _report_source_type(self, derive_source_type: bool) -> str:
        """Tell the type of source the report is saved under, as a whole: its inputs' if it is to be derived, and otherwise the reporter's own."""
        if derive_source_type:
            return self._inherited_source_type(self._loaded_source_types or set())
        return self.__data_generator_base__

    def _output_result(
        self,
        output_description: dict[str, Any],
        report_source_type: str,
        belief_time: datetime,
        belief_horizon: timedelta | None,
    ) -> dict[str, Any]:
        """Turn the frame an output names into the result to record on its sensor, telling the type of source each of its beliefs is saved under."""
        result = copy(output_description)

        name = output_description["name"]

        output_data = self.data[name]

        if isinstance(output_data, tb.BeliefsDataFrame):
            # if column is missing, use the first column
            column = output_description.get("column", output_data.columns[0])
            output_data = output_data.rename(columns={column: "event_value"})[
                ["event_value"]
            ]
            output_data = self._clean_belief_dataframe(
                output_data,
                belief_time,
                belief_horizon,
                event_resolution=output_description["sensor"].event_resolution,
            )

        elif isinstance(output_data, tb.BeliefsSeries):
            output_data = self._clean_belief_series(
                output_data, belief_time, belief_horizon
            )
        output_unit = self._get_output_target_unit(name)
        if output_unit is not None:
            output_data *= _conversion_factors(
                output_data,
                from_unit=output_unit,
                to_unit=output_description["sensor"].unit,
                event_resolution=output_description["sensor"].event_resolution,
            )

        result["data"] = output_data
        marker = self._get_output_source_type_marker(name)
        if marker is not None:
            result[self._SOURCE_TYPES_KEY] = self._marked_source_types(
                marker, name, output_data
            )
        else:
            result[self._SOURCE_TYPES_KEY] = np.full(
                len(output_data), report_source_type, dtype=object
            )
        return result

    def _get_output_source_type_marker(self, name: str) -> str | None:
        """Tell the name of the frame that says which events of the named output are derived from forecasts, if its config names one."""
        for required_output in self._config["required_output"]:
            if required_output.get("name") == name:
                return required_output.get("source_type_from")
        return None

    def _marked_source_types(
        self, marker: str, name: str, output_data: tb.BeliefsDataFrame
    ) -> np.ndarray:
        """Tell the type of source each belief of an output is saved under, from the boolean frame its config names in `source-type-from`.

        Events where the frame is true are derived from forecasts, so they are saved under a forecaster-type source,
        and the others under the reporter's own type.
        The frame is matched to the output by event start, and has to say something about every event of the output,
        as an event it leaves out could be taken for one derived from firm data only.

        :param marker:      The name of the boolean frame.
        :param name:        The name of the output, to say which one is at fault.
        :param output_data: The output, as it is to be saved.
        :raises ValueError: If the frame is not one column of booleans, or leaves out events of the output.
        """
        is_forecast = self.data[marker]
        if isinstance(is_forecast, pd.DataFrame):
            if len(is_forecast.columns) != 1:
                raise ValueError(
                    f"Output `{name}` takes its source types from `{marker}`, which has {len(is_forecast.columns)} columns, rather than one column of booleans."
                )
            is_forecast = is_forecast.iloc[:, 0]
        if not isinstance(is_forecast, pd.Series) or not pd.api.types.is_bool_dtype(
            is_forecast.dtype
        ):
            raise ValueError(
                f"Output `{name}` takes its source types from `{marker}`, which does not hold booleans."
                " Compute it as a boolean frame, for instance with the `isna` method."
            )
        if isinstance(is_forecast.index, pd.MultiIndex):
            if "event_start" not in is_forecast.index.names:
                raise ValueError(
                    f"Output `{name}` takes its source types from `{marker}`, which is not indexed by event start."
                )
            # an event with several beliefs is derived from forecasts if any of them is
            is_forecast = is_forecast.groupby(level="event_start").any()
        elif not is_forecast.index.is_unique:
            is_forecast = is_forecast.groupby(level=0).any()

        event_starts = output_data.index.get_level_values("event_start")
        missing = ~event_starts.isin(is_forecast.index)
        if missing.any():
            raise ValueError(
                f"Output `{name}` takes its source types from `{marker}`, which says nothing about {int(missing.sum())} of its {len(event_starts)} events,"
                f" the first starting at {event_starts[missing][0]}."
                f" Give `{marker}` a value for every event of `{name}`, for instance by reindexing it like `{name}` (with the `reindex_like` method) before computing it."
            )
        return np.where(
            is_forecast.reindex(event_starts).to_numpy(dtype=bool),
            "forecaster",
            self.__data_generator_base__,
        ).astype(object)

    def _assign_sensors_and_source(
        self, results: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Assign each result its sensor, and each of its beliefs this report's source of the type `_compute_report` told for it.

        A result without such types, such as one from a subclass computing its own report, gets the reporter's own source throughout, as any data generator's results do.
        """
        for result in results:
            source_types = result.pop(self._SOURCE_TYPES_KEY, None)
            if source_types is None:
                super()._assign_sensors_and_source([result])
                continue
            data = result["data"]
            data.sensor = result["sensor"]
            sources = np.empty(len(data), dtype=object)
            for source_type in pd.unique(source_types):
                with self._saving_as(source_type):
                    sources[source_types == source_type] = self.data_source
            index = data.index
            data.index = pd.MultiIndex.from_arrays(
                [
                    sources if name == "source" else index.get_level_values(name)
                    for name in index.names
                ],
                names=index.names,
            )
        return results

    def _clean_belief_series(
        self,
        belief_series: tb.BeliefsSeries,
        belief_time: datetime | None = None,
        belief_horizon: timedelta | None = None,
    ) -> tb.BeliefsDataFrame:
        """Create a BeliefDataFrame from a BeliefsSeries creating the necessary indexes."""

        belief_series = belief_series.to_frame("event_value")
        if belief_horizon is not None:
            belief_time = (
                belief_series["event_start"]
                + belief_series.event_resolution
                - belief_horizon
            )
        belief_series["belief_time"] = belief_time
        belief_series["cumulative_probability"] = 0.5
        belief_series["source"] = self.data_source
        belief_series = belief_series.set_index(
            ["belief_time", "source", "cumulative_probability"], append=True
        )

        return belief_series

    def _clean_belief_dataframe(
        self,
        bdf: tb.BeliefsDataFrame,
        belief_time: datetime | None = None,
        belief_horizon: timedelta | None = None,
        event_resolution: timedelta | None = None,
    ) -> tb.BeliefsDataFrame:
        """Add missing indexes to build a proper BeliefDataFrame.

        :param event_resolution: The resolution the events are recorded with, from whose ends a belief horizon counts back.
                                 Defaults to the resolution of the frame, which may still be that of its inputs.
        """
        if event_resolution is None:
            event_resolution = bdf.event_resolution

        # filing the missing indexes with default values:
        if "belief_time" not in bdf.index.names:
            if belief_horizon is not None:
                # In case that all the index but `event_start` are dropped
                if (
                    isinstance(bdf.index, pd.DatetimeIndex)
                    and bdf.index.name == "event_start"
                ):
                    event_start = bdf.index
                else:
                    event_start = bdf.index.get_event_values("event_start")

                belief_time = event_start + event_resolution - belief_horizon
            else:
                belief_time = [belief_time] * len(bdf)
            bdf["belief_time"] = belief_time

            bdf = bdf.set_index("belief_time", append=True)

        if "cumulative_probability" not in bdf.index.names:
            bdf["cumulative_probability"] = [0.5] * len(bdf)
            bdf = bdf.set_index("cumulative_probability", append=True)

        if "source" not in bdf.index.names:
            bdf["source"] = [self.data_source] * len(bdf)
            bdf = bdf.set_index("source", append=True)

        return bdf

    def get_object_or_literal(self, value: Any, method: str) -> Any:
        """This method allows using the dataframes as inputs of the Pandas methods that
        are run in the transformations. Make sure that they have been created before accessed.

        This works by putting the symbol `@` in front of the name of the dataframe that we want to reference.
        For instance, to reference the dataframe test_df, which lives in self.data, we would do `@test_df`.

        This functionality is disabled for methods `eval`and `query` to avoid interfering their internal behaviour
        given that they also use `@` to allow using local variables.

        Example:
        >>> self.get_object_or_literal(["@df_wind", "@df_solar"], "sum")
        [<BeliefsDataFrame for Wind Turbine sensor>, <BeliefsDataFrame for Solar Panel sensor>]
        """

        if method in ["eval", "query"]:
            if isinstance(value, str) and value.startswith("@"):
                current_app.logger.debug(
                    "Cannot reference objects in self.data using the method eval or query. That is because these methods use the symbol `@` to make reference to local variables."
                )
            return value

        if isinstance(value, str) and value.startswith("@"):
            value = value.replace("@", "")
            check_transformation_argument(self.data[value])
            return self.data[value]

        if isinstance(value, list):
            return [self.get_object_or_literal(v, method) for v in value]

        return value

    def _process_pandas_args(self, args: list, method: str) -> list:
        """This method applies the function get_object_or_literal to all the arguments
        to detect where to replace a string "@<object-name>" with the actual object stored in `self.data["<object-name>"]`.
        """
        for i in range(len(args)):
            args[i] = self.get_object_or_literal(args[i], method)
        return args

    def _process_pandas_kwargs(self, kwargs: dict, method: str) -> dict:
        """This method applies the function get_object_or_literal to all the keyword arguments
        to detect where to replace a string "@<object-name>" with the actual object stored in `self.data["<object-name>"]`.
        """
        for k, v in kwargs.items():
            kwargs[k] = self.get_object_or_literal(v, method)
        return kwargs

    def _apply_transformations(self):
        """Convert the series using the given list of transformation specs, which is called in the order given.

        Each transformation specs should include a 'method' key specifying a method name of a Pandas DataFrame.

        Optionally, 'args' and 'kwargs' keys can be specified to pass on arguments or keyword arguments to the given method.

        All data exchange is made through the dictionary `self.data`. The superclass Reporter already fetches BeliefsDataFrames of
        the sensors and saves them in the self.data dictionary fields  `sensor_<sensor_id>`. In case you need to perform complex operations on dataframes, you can
        split the operations in several steps and saving the intermediate results using the fields `df-input` and `df-output` for the
        input and output dataframes, respectively.

        Example:

        The example below converts from hourly meter readings in kWh to electricity demand in kW:
            transformations = [
                {"method": "diff"},
                {"method": "shift", "kwargs": {"periods": -1}},
                {"method": "head", "args": [-1]},
            ],
        """

        def _any_empty(objs):
            for o in objs:
                if isinstance(o, (pd.Series, pd.DataFrame)) and o.empty:
                    return True
            return False

        previous_df = None
        trusted_pseudo_methods = pseudo_methods()

        for _transformation in self._config.get("transformations"):
            transformation = deepcopy(_transformation)

            df_input = transformation.get(
                "df_input", previous_df
            )  # default is using the previous transformation output
            df_output = transformation.get(
                "df_output", df_input
            )  # default is OUTPUT = INPUT.method()

            method = transformation.get("method")
            _property = transformation.get("_property")
            check_transformation_step(
                self.data[df_input], method, _property, trusted_pseudo_methods
            )
            args = self._process_pandas_args(transformation.get("args", []), method)
            kwargs = self._process_pandas_kwargs(
                transformation.get("kwargs", {}), method
            )

            # Possibly skip transformation if dealing with an empty Series/DataFrame
            skip_if_empty = transformation.get("skip_if_empty", False)

            if method:
                if (_any_empty(args) or _any_empty(kwargs.values())) and skip_if_empty:
                    self.data[df_output] = self.data[df_input]
                else:
                    self.data[df_output] = getattr(self.data[df_input], method)(
                        *args, **kwargs
                    )
            elif _property:
                self.data[df_output] = getattr(self.data[df_input], _property)

            previous_df = df_output
