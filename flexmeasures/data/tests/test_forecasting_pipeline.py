from __future__ import annotations

import pytest

import itertools
import logging
import subprocess
import sys
import warnings
import numpy as np
import pandas as pd
from datetime import datetime, timedelta

from darts import TimeSeries
from marshmallow import ValidationError
from sqlalchemy import delete as sa_delete, func, inspect as sa_inspect, select
from timely_beliefs import NominalDuration
from timely_beliefs.sensors.func_store.knowledge_horizons import x_days_ago_at_y_oclock

from flexmeasures.data.models.forecasting.custom_models import (
    base_model as base_model_module,
)
from flexmeasures.data.models.forecasting import custom_models
from flexmeasures.data.models.forecasting.custom_models.base_model import (
    BaseModel,
    default_n_jobs,
)
from flexmeasures.data.models.forecasting.custom_models.lgbm_model import CustomLGBM
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.forecasting.exceptions import NotEnoughDataException
from flexmeasures.data.models.forecasting.utils import (
    apply_forecast_post_processing,
    data_to_bdf,
)
from flexmeasures.data.models.forecasting.pipelines import base as pipelines_base
from flexmeasures.data.models.forecasting.pipelines.base import (
    BasePipeline,
    _realized_column,
)
from flexmeasures.data.models.forecasting.pipelines.train import (
    TrainPipeline,
    derive_daily_lag_steps,
)
from flexmeasures.data.models.generic_assets import (
    GenericAsset as Asset,
    GenericAssetType,
)
from flexmeasures.data.models.forecasting.pipelines import TrainPredictPipeline
from flexmeasures.data.schemas.forecasting.pipeline import (
    ForecasterParametersSchema,
    TrainPredictPipelineConfigSchema,
)
from flexmeasures.data.models.forecasting.pipelines.train_predict import (
    _load_job_config_payload,
    _load_job_parameters_payload,
    _make_job_config_payload,
    _make_job_parameters_payload,
    run_train_predict_cycle_job,
)
from flexmeasures.data.models.time_series import Sensor, TimedBelief
from flexmeasures.data.queries.utils import simplify_index
from flexmeasures.data.schemas.sensors import SensorReference
from flexmeasures.utils.job_utils import work_on_rq
from flexmeasures.utils.time_utils import as_server_time
from flexmeasures.data.services import forecasting as forecasting_service
from flexmeasures.data.services.forecasting import (
    handle_forecasting_exception,
    save_forecast,
)


def _contains_orm_instance(value) -> bool:
    inspection = sa_inspect(value, raiseerr=False)
    if inspection is not None and hasattr(inspection, "object"):
        return True

    if isinstance(value, dict):
        return any(_contains_orm_instance(v) for v in value.values())
    if isinstance(value, (list, tuple, set)):
        return any(_contains_orm_instance(v) for v in value)
    return False


def test_train_predict_job_config_payload_preserves_plain_fields(
    setup_fresh_test_forecast_data,
):
    future_regressor = setup_fresh_test_forecast_data["irradiance-sensor"]
    past_regressor = setup_fresh_test_forecast_data["solar-sensor-1"]
    annotation_asset = future_regressor.generic_asset

    config = {
        "model": "CustomLGBM",
        "future_regressors": [future_regressor],
        "past_regressors": [past_regressor],
        "annotation_regressors": [
            {
                "asset": annotation_asset,
                "annotation_type": "label",
                "name": "shutdown",
            }
        ],
        "missing_threshold": 0.25,
        "plain_future_option": {
            "lower": "0 kW",
            "upper": "20 kW",
            "snap": {"0 kW": ["0 kW", "4 kW"]},
        },
    }

    payload = _make_job_config_payload(config)

    assert "future_regressors" not in payload
    assert "past_regressors" not in payload
    assert payload["future_regressor_ids"] == [future_regressor.id]
    assert payload["past_regressor_ids"] == [past_regressor.id]
    assert payload["annotation_regressors"] == [
        {
            "asset": annotation_asset.id,
            "annotation_type": "label",
            "name": "shutdown",
        }
    ]
    assert payload["plain_future_option"] == config["plain_future_option"]
    assert not _contains_orm_instance(payload)

    restored_config = _load_job_config_payload(payload)

    assert restored_config["future_regressors"] == [future_regressor]
    assert restored_config["past_regressors"] == [past_regressor]
    assert restored_config["annotation_regressors"] == payload["annotation_regressors"]
    assert restored_config["plain_future_option"] == config["plain_future_option"]


def test_train_predict_job_config_payload_round_trips_sensor_references(
    app,
    clean_redis,
    setup_fresh_test_forecast_data,
    setup_accounts_fresh_db,
    fresh_db,
):
    target_sensor = setup_fresh_test_forecast_data["solar-sensor"]
    regressor_sensor = setup_fresh_test_forecast_data["irradiance-sensor"]
    source = fresh_db.session.execute(
        select(DataSource).filter_by(name="Seita", type="demo script")
    ).scalar_one()
    account = setup_accounts_fresh_db["Prosumer"]
    pipeline = TrainPredictPipeline(
        config={
            "train-start": "2025-01-01T00:00:00+00:00",
            "future-regressors": [
                {
                    "sensor": regressor_sensor.id,
                    "sources": [source.id],
                    "source-types": ["demo script"],
                    "exclude-source-types": ["forecaster"],
                    "source-account": [account.id],
                }
            ],
        }
    )
    config = pipeline._config

    payload = _make_job_config_payload(config)

    assert payload["future_regressor_ids"] == [
        {
            "sensor": regressor_sensor.id,
            "sources": [source.id],
            "source-types": ["demo script"],
            "exclude-source-types": ["forecaster"],
            "source-account": [account.id],
        }
    ]
    assert not _contains_orm_instance(payload)

    restored_config = _load_job_config_payload(payload)
    restored_regressor = restored_config["future_regressors"][0]
    assert isinstance(restored_regressor, SensorReference)
    assert restored_regressor.sensor == regressor_sensor
    assert restored_regressor.sources == [source]
    assert restored_regressor.source_types == ["demo script"]
    assert restored_regressor.exclude_source_types == ["forecaster"]
    assert restored_regressor.source_account == [account]

    queued_result = pipeline.compute(
        as_job=True,
        parameters={
            "sensor": target_sensor.id,
            "start": "2025-01-08T00:00:00+00:00",
            "end": "2025-01-08T02:00:00+00:00",
            "max-forecast-horizon": "PT1H",
            "forecast-frequency": "PT1H",
        },
    )
    queued_job = app.queues["forecasting"].fetch_job(queued_result["job_id"])
    assert queued_job is not None
    queued_config = queued_job.kwargs["config"]
    assert queued_config["future_regressor_ids"] == payload["future_regressor_ids"]
    assert not _contains_orm_instance(queued_config)
    queued_regressor = _load_job_config_payload(queued_config)["future_regressors"][0]
    assert isinstance(queued_regressor, SensorReference)
    assert queued_regressor.sources == [source]
    assert queued_regressor.source_account == [account]


def test_train_predict_job_parameters_payload_round_trips_a_filtered_target(
    setup_fresh_test_forecast_data,
    fresh_db,
):
    """A target carrying source filters survives the trip through a queued job."""
    target_sensor = setup_fresh_test_forecast_data["solar-sensor"]
    source = fresh_db.session.execute(
        select(DataSource).filter_by(name="Seita", type="demo script")
    ).scalar_one()
    parameters = ForecasterParametersSchema().load(
        {
            "sensor": {"sensor": target_sensor.id, "sources": [source.id]},
            "start": "2025-01-08T00:00:00+00:00",
            "end": "2025-01-08T02:00:00+00:00",
            "max-forecast-horizon": "PT1H",
            "forecast-frequency": "PT1H",
        }
    )

    payload = _make_job_parameters_payload(parameters)

    assert payload["sensor_id"]["sensor"] == target_sensor.id
    assert payload["sensor_id"]["sources"] == [source.id]
    # Forecasts are recorded on the sensor itself, not on a source-filtered view of it.
    assert payload["sensor_to_save_id"] == target_sensor.id
    assert not _contains_orm_instance(payload)

    restored_parameters = _load_job_parameters_payload(payload)
    restored_target = restored_parameters["sensor"]

    assert isinstance(restored_target, SensorReference)
    assert restored_target.sensor == target_sensor
    assert restored_target.sources == [source]
    assert restored_parameters["sensor_to_save"] == target_sensor


def test_load_data_all_beliefs_applies_regressor_source_filters(
    setup_fresh_test_forecast_data,
    fresh_db,
):
    target_sensor = setup_fresh_test_forecast_data["solar-sensor"]
    regressor_sensor = setup_fresh_test_forecast_data["irradiance-sensor"]
    selected_source = fresh_db.session.execute(
        select(DataSource).filter_by(name="Seita", type="demo script")
    ).scalar_one()
    excluded_source = DataSource(name="excluded-regressor-source", type="forecaster")
    excluded_value = -999.0
    fresh_db.session.add_all(
        [
            excluded_source,
            TimedBelief(
                sensor=regressor_sensor,
                event_start=as_server_time(datetime(2025, 1, 2)),
                event_value=excluded_value,
                belief_horizon=timedelta(hours=6),
                source=excluded_source,
            ),
        ]
    )
    fresh_db.session.commit()
    regressor_reference = SensorReference(
        sensor=regressor_sensor,
        sources=[selected_source],
    )
    pipeline = BasePipeline(
        target_sensor=target_sensor,
        future_regressors=[regressor_reference],
        past_regressors=[],
        n_steps_to_predict=1,
        max_forecast_horizon=1,
        forecast_frequency=1,
        event_starts_after=as_server_time(datetime(2025, 1, 1)),
        event_ends_before=as_server_time(datetime(2025, 1, 3)),
    )

    loaded_data = pipeline.load_data_all_beliefs()

    assert (
        excluded_value
        in regressor_sensor.search_beliefs(
            source=[excluded_source], most_recent_beliefs_only=False
        )["event_value"].values
    )
    assert excluded_value not in loaded_data[pipeline.future_regressors[0]].values
    assert loaded_data[pipeline.future_regressors[0]].notna().any()


def _load_target_values(target_sensor, regressor_sensor) -> pd.Series:
    """The target column that belief loading produces for this target sensor or reference."""
    pipeline = BasePipeline(
        target_sensor=target_sensor,
        future_regressors=[regressor_sensor],
        past_regressors=[],
        n_steps_to_predict=1,
        max_forecast_horizon=1,
        forecast_frequency=1,
        event_starts_after=as_server_time(datetime(2025, 1, 1)),
        event_ends_before=as_server_time(datetime(2025, 1, 3)),
    )
    return pipeline.load_data_all_beliefs()[pipeline.target]


@pytest.mark.parametrize(
    "timezone, utc_offsets",
    [
        ("Europe/Amsterdam", ["+02:00", "+01:00"]),
        # Hours start at half past the hour in UTC
        ("Australia/Adelaide", ["+10:30", "+09:30"]),
    ],
)
def test_load_data_all_beliefs_keeps_event_starts_around_a_clock_change(
    setup_fresh_test_forecast_data, fresh_db, timezone, utc_offsets
):
    """Hourly data that includes the hour that occurs twice keeps its event starts, as they are on the sensor's own slots already."""
    source = fresh_db.session.scalars(
        select(DataSource).filter_by(name="Seita", type="demo script")
    ).one()
    sensor = Sensor(
        name="hourly sensor",
        generic_asset=setup_fresh_test_forecast_data["solar-sensor"].generic_asset,
        unit="kW",
        event_resolution=timedelta(hours=1),
        timezone=timezone,
    )
    day = "2025-10-26" if timezone == "Europe/Amsterdam" else "2025-04-06"
    event_starts = pd.date_range(day, periods=25, freq="h", tz=timezone)
    assert [str(t)[-6:] for t in event_starts if t.hour == 2] == utc_offsets
    fresh_db.session.add_all(
        TimedBelief(
            sensor=sensor,
            source=source,
            event_start=event_start,
            belief_horizon=timedelta(0),
            event_value=value,
        )
        for value, event_start in enumerate(event_starts.tz_convert("UTC"))
    )
    fresh_db.session.flush()

    pipeline = BasePipeline(
        target_sensor=sensor,
        future_regressors=[],
        past_regressors=[],
        n_steps_to_predict=1,
        max_forecast_horizon=1,
        forecast_frequency=1,
        event_starts_after=event_starts[0],
        event_ends_before=event_starts[-1] + timedelta(hours=1),
    )
    loaded_data = pipeline.load_data_all_beliefs()

    assert loaded_data["event_start"].dt.tz_localize("UTC").tolist() == list(
        event_starts
    )
    assert loaded_data[pipeline.target].tolist() == list(range(25))


def test_load_data_all_beliefs_applies_target_source_filters(
    setup_fresh_test_forecast_data,
    fresh_db,
):
    """A source-filtered target is trained on the beliefs of the sources it names, and no others."""
    target_sensor = setup_fresh_test_forecast_data["solar-sensor"]
    regressor_sensor = setup_fresh_test_forecast_data["irradiance-sensor"]
    selected_source = fresh_db.session.execute(
        select(DataSource).filter_by(name="Seita", type="demo script")
    ).scalar_one()
    excluded_source = DataSource(name="excluded-target-source", type="demo script")
    excluded_value = -999.0
    fresh_db.session.add_all(
        [
            excluded_source,
            TimedBelief(
                sensor=target_sensor,
                event_start=as_server_time(datetime(2025, 1, 2)),
                event_value=excluded_value,
                belief_horizon=timedelta(hours=0),
                source=excluded_source,
            ),
        ]
    )
    fresh_db.session.commit()

    # Without filters, every source counts but forecasters, so the second script source wins the collision.
    assert excluded_value in _load_target_values(target_sensor, regressor_sensor).values

    target_values = _load_target_values(
        SensorReference(sensor=target_sensor, sources=[selected_source]),
        regressor_sensor,
    )

    assert excluded_value not in target_values.values
    assert target_values.notna().any()


def test_load_data_all_beliefs_target_reference_replaces_the_forecaster_exclusion(
    setup_fresh_test_forecast_data,
    fresh_db,
):
    """Naming sources on the target says what the truth is, in place of the default of leaving forecasters out."""
    target_sensor = setup_fresh_test_forecast_data["solar-sensor"]
    regressor_sensor = setup_fresh_test_forecast_data["irradiance-sensor"]
    forecaster_source = DataSource(name="target-forecaster", type="forecaster")
    forecast_value = -777.0
    fresh_db.session.add_all(
        [
            forecaster_source,
            TimedBelief(
                sensor=target_sensor,
                event_start=as_server_time(datetime(2025, 1, 2)),
                event_value=forecast_value,
                belief_horizon=timedelta(hours=0),
                source=forecaster_source,
            ),
        ]
    )
    fresh_db.session.commit()

    assert (
        forecast_value
        not in _load_target_values(target_sensor, regressor_sensor).values
    )
    assert (
        forecast_value
        in _load_target_values(
            SensorReference(sensor=target_sensor, sources=[forecaster_source]),
            regressor_sensor,
        ).values
    )


def _add_colliding_beliefs(db, sensor, sources_and_values):
    """Record one belief per source about the same event, all with the same belief time."""
    db.session.add_all(
        [
            TimedBelief(
                sensor=sensor,
                event_start=as_server_time(datetime(2025, 1, 2)),
                event_value=value,
                belief_horizon=timedelta(hours=6),
                source=source,
            )
            for source, value in sources_and_values
        ]
    )
    db.session.commit()


def _load_regressor_values(target_sensor, regressor) -> pd.Series:
    pipeline = BasePipeline(
        target_sensor=target_sensor,
        future_regressors=[regressor],
        past_regressors=[],
        n_steps_to_predict=1,
        max_forecast_horizon=1,
        forecast_frequency=1,
        event_starts_after=as_server_time(datetime(2025, 1, 1)),
        event_ends_before=as_server_time(datetime(2025, 1, 3)),
    )
    loaded_data = pipeline.load_data_all_beliefs()
    assert not loaded_data.duplicated(subset=["event_start", "belief_time"]).any()
    return loaded_data[pipeline.future_regressors[0]]


@pytest.mark.parametrize(
    "first_day, window_start, now, window_end",
    [
        # A winter week, starting and ending halfway through a day
        ("2024-12-30", "2024-12-31 18:00", "2025-01-03 07:15", "2025-01-06 07:15"),
        # A window starting right after a day of 23 hours, of which the daily reading's nominal 24 hours reach into the window
        ("2025-03-28", "2025-03-31 00:00", "2025-04-04 07:15", "2025-04-07 07:15"),
    ],
    ids=["mid-day", "after-short-day"],
)
@pytest.mark.parametrize(
    "resolution", [NominalDuration(days=1), timedelta(days=1)], ids=["P1D", "PT24H"]
)
def test_daily_regressor_holds_for_the_whole_day(
    setup_fresh_test_forecast_data,
    fresh_db,
    resolution,
    first_day,
    window_start,
    now,
    window_end,
):
    """The model sees a daily reading on every 15-minute row of its day, also on days that are only partly in the window."""
    timezone = "Europe/Amsterdam"
    window_start, now, window_end = (
        pd.Timestamp(t, tz=timezone) for t in (window_start, now, window_end)
    )
    asset = setup_fresh_test_forecast_data["solar-sensor"].generic_asset
    target_sensor = Sensor(
        name="quarter-hourly load",
        generic_asset=asset,
        unit="kW",
        event_resolution=timedelta(minutes=15),
        timezone=timezone,
    )
    daily_sensor = Sensor(
        name="day number",
        generic_asset=asset,
        unit="",
        event_resolution=resolution,
        timezone=timezone,
    )
    source = fresh_db.session.execute(
        select(DataSource).filter_by(name="Seita", type="demo script")
    ).scalar_one()
    fresh_db.session.add_all([target_sensor, daily_sensor])
    days = pd.date_range(first_day, periods=14, freq="D", tz=timezone)
    # The day number does not go up steadily, so that a value of a neighbouring day or an interpolated one stands out
    value_per_day = {day: float(day.day**2) for day in days}
    fresh_db.session.add_all(
        [
            TimedBelief(
                sensor=daily_sensor,
                event_start=day,
                belief_time=days[0] - pd.Timedelta(days=7),
                event_value=value,
                source=source,
            )
            for day, value in value_per_day.items()
        ]
        + [
            TimedBelief(
                sensor=target_sensor,
                event_start=event_start,
                belief_horizon=timedelta(0),
                event_value=1.0,
                source=source,
            )
            for event_start in pd.date_range(
                window_start, now, freq="15min", inclusive="left"
            )
        ]
    )
    fresh_db.session.commit()

    pipeline = BasePipeline(
        target_sensor=target_sensor,
        future_regressors=[daily_sensor],
        past_regressors=[],
        n_steps_to_predict=1,
        max_forecast_horizon=(window_end - now) // pd.Timedelta(minutes=15),
        forecast_frequency=1,
        event_starts_after=window_start,
        event_ends_before=now,
        predict_start=now,
    )
    _, future_covariates, _, _ = pipeline.split_data_all_beliefs(
        pipeline.load_data_all_beliefs(), is_predict_pipeline=True
    )

    seen = future_covariates[0]
    event_starts = seen.time_index.tz_localize("UTC").tz_convert(timezone)
    assert event_starts[0] == window_start
    assert event_starts[-1] >= window_end
    np.testing.assert_array_equal(
        seen.values().ravel(),
        [value_per_day[event_start.normalize()] for event_start in event_starts],
    )


@pytest.mark.parametrize("as_reference", [False, True])
@pytest.mark.parametrize(
    "resolution, attributes, expected",
    [
        (timedelta(hours=1), {}, "hold"),
        (timedelta(hours=1), {"interpolate": "monotone"}, "curve"),
        (timedelta(0), {}, "line"),
    ],
)
def test_hourly_regressor_is_spread_as_its_sensor_says(
    setup_fresh_test_forecast_data,
    fresh_db,
    as_reference,
    resolution,
    attributes,
    expected,
):
    """The model sees hourly readings held or on a curve, and hourly instants on straight lines, also if the regressor is a reference to the sensor."""
    timezone = "Europe/Amsterdam"
    window_start = pd.Timestamp("2025-01-01 00:30", tz=timezone)
    now = pd.Timestamp("2025-01-03 00:00", tz=timezone)
    asset = setup_fresh_test_forecast_data["solar-sensor"].generic_asset
    target_sensor, hourly_sensor = (
        Sensor(
            name=name,
            generic_asset=asset,
            unit="kW",
            event_resolution=sensor_resolution,
            timezone=timezone,
            attributes=sensor_attributes,
        )
        for name, sensor_resolution, sensor_attributes in (
            ("quarter-hourly load", timedelta(minutes=15), {}),
            ("hourly weather", resolution, attributes),
        )
    )
    source = fresh_db.session.execute(
        select(DataSource).filter_by(name="Seita", type="demo script")
    ).scalar_one()
    fresh_db.session.add_all([target_sensor, hourly_sensor])
    hours = pd.date_range("2025-01-01", periods=80, freq="h", tz=timezone)
    readings = pd.Series([float(hour.hour**2) for hour in hours], index=hours)
    fresh_db.session.add_all(
        [
            TimedBelief(
                sensor=hourly_sensor,
                event_start=hour,
                belief_time=hours[0] - pd.Timedelta(days=1),
                event_value=value,
                source=source,
            )
            for hour, value in readings.items()
        ]
        + [
            TimedBelief(
                sensor=target_sensor,
                event_start=event_start,
                belief_horizon=timedelta(0),
                event_value=1.0,
                source=source,
            )
            for event_start in pd.date_range(
                window_start, now, freq="15min", inclusive="left"
            )
        ]
    )
    fresh_db.session.commit()

    pipeline = BasePipeline(
        target_sensor=target_sensor,
        future_regressors=[
            SensorReference(sensor=hourly_sensor) if as_reference else hourly_sensor
        ],
        past_regressors=[],
        n_steps_to_predict=1,
        max_forecast_horizon=96,
        forecast_frequency=1,
        event_starts_after=window_start,
        event_ends_before=now,
        predict_start=now,
    )
    _, future_covariates, _, _ = pipeline.split_data_all_beliefs(
        pipeline.load_data_all_beliefs(), is_predict_pipeline=True
    )
    seen = future_covariates[0].to_series()
    seen.index = seen.index.tz_localize("UTC").tz_convert(timezone)
    assert seen.index[0] == window_start

    first_full_hour = pd.Timestamp("2025-01-01 01:00", tz=timezone)
    full_hours = seen[first_full_hour : now + timedelta(hours=23, minutes=45)]
    averages = full_hours.resample("h").mean()
    recorded = readings[averages.index]
    steps_within_hours = full_hours.groupby(full_hours.index.floor("h")).nunique()
    if expected == "line":
        at_the_hour = full_hours[full_hours.index.minute == 0]
        np.testing.assert_allclose(at_the_hour, recorded)
        np.testing.assert_allclose(
            full_hours[pd.Timestamp("2025-01-02 10:30", tz=timezone)],
            (10**2 + 11**2) / 2,
        )
    else:
        np.testing.assert_allclose(averages, recorded, atol=1e-9)
        assert (steps_within_hours.max() > 1) == (expected == "curve")


def test_calendar_day_regressor_of_a_24_hour_target(
    setup_fresh_test_forecast_data, fresh_db, caplog
):
    """A regressor per calendar day can be compared with a target per 24 hours, and its readings are not repeated."""
    asset = setup_fresh_test_forecast_data["solar-sensor"].generic_asset
    target_sensor, daily_sensor = (
        Sensor(
            name=name,
            generic_asset=asset,
            unit="kW",
            event_resolution=resolution,
            timezone="UTC",
        )
        for name, resolution in (
            ("load per 24 hours", timedelta(hours=24)),
            ("regressor per day", NominalDuration(days=1)),
        )
    )
    source = fresh_db.session.execute(
        select(DataSource).filter_by(name="Seita", type="demo script")
    ).scalar_one()
    days = pd.date_range("2025-01-01", periods=6, freq="D", tz="UTC")
    fresh_db.session.add_all([target_sensor, daily_sensor])
    fresh_db.session.add_all(
        TimedBelief(
            sensor=sensor,
            event_start=day,
            belief_horizon=timedelta(0),
            event_value=float(day.day),
            source=source,
        )
        for sensor in (target_sensor, daily_sensor)
        for day in days
    )
    fresh_db.session.commit()

    pipeline = BasePipeline(
        target_sensor=target_sensor,
        future_regressors=[],
        past_regressors=[daily_sensor],
        n_steps_to_predict=1,
        max_forecast_horizon=1,
        forecast_frequency=1,
        event_starts_after=days[1],
        event_ends_before=days[-1],
    )
    with caplog.at_level(logging.WARNING):
        loaded = pipeline.load_data_all_beliefs()
    assert "Error during custom resample" not in caplog.text
    seen = loaded.set_index("event_start")[pipeline.past_regressors[0]].dropna()
    assert seen.tolist() == [float(start.day) for start in seen.index]


def test_load_data_all_beliefs_resolves_source_collisions_by_list_order(
    setup_fresh_test_forecast_data,
    fresh_db,
):
    """The order of an explicit sources list decides which equally-timed belief wins."""
    target_sensor = setup_fresh_test_forecast_data["solar-sensor"]
    regressor_sensor = setup_fresh_test_forecast_data["irradiance-sensor"]
    source_a = DataSource(name="colliding-source-a", type="forecaster")
    source_b = DataSource(name="colliding-source-b", type="forecaster")
    value_a = -111.0
    value_b = -222.0
    fresh_db.session.add_all([source_a, source_b])
    _add_colliding_beliefs(
        fresh_db, regressor_sensor, [(source_a, value_a), (source_b, value_b)]
    )

    values = _load_regressor_values(
        target_sensor,
        SensorReference(sensor=regressor_sensor, sources=[source_a, source_b]),
    )
    assert value_a in values.values
    assert value_b not in values.values

    values = _load_regressor_values(
        target_sensor,
        SensorReference(sensor=regressor_sensor, sources=[source_b, source_a]),
    )
    assert value_b in values.values
    assert value_a not in values.values

    values = _load_regressor_values(
        target_sensor,
        SensorReference(
            sensor=regressor_sensor, sources=[source_a, source_b, source_a]
        ),
    )
    assert value_a in values.values
    assert value_b not in values.values


def test_load_data_all_beliefs_uses_latest_version_within_source_family(
    setup_fresh_test_forecast_data,
    fresh_db,
):
    """Belief loading keeps the latest version of each source family."""
    target_sensor = setup_fresh_test_forecast_data["solar-sensor"]
    regressor_sensor = setup_fresh_test_forecast_data["irradiance-sensor"]
    old_source = DataSource(
        name="versioned-source", type="forecaster", model="test-model", version="1.0.0"
    )
    new_source = DataSource(
        name="versioned-source", type="forecaster", model="test-model", version="2.0.0"
    )
    old_value = -111.0
    new_value = -222.0
    fresh_db.session.add_all([old_source, new_source])
    _add_colliding_beliefs(
        fresh_db, regressor_sensor, [(new_source, new_value), (old_source, old_value)]
    )

    values = _load_regressor_values(target_sensor, regressor_sensor)
    assert new_value in values.values
    assert old_value not in values.values


def test_load_data_all_beliefs_resolves_cross_family_collisions_by_source_id(
    setup_fresh_test_forecast_data,
    fresh_db,
):
    """Without an explicit sources list, the highest source ID wins on collisions."""
    target_sensor = setup_fresh_test_forecast_data["solar-sensor"]
    regressor_sensor = setup_fresh_test_forecast_data["irradiance-sensor"]
    lower_id_source = DataSource(
        name="lower-id-source",
        type="forecaster",
        model="unrelated-model-a",
        version="production",
    )
    higher_id_source = DataSource(
        name="higher-id-source",
        type="forecaster",
        model="unrelated-model-b",
        version="dev-main",
    )
    lower_id_value = -111.0
    higher_id_value = -222.0
    fresh_db.session.add_all([lower_id_source, higher_id_source])
    _add_colliding_beliefs(
        fresh_db,
        regressor_sensor,
        [
            (lower_id_source, lower_id_value),
            (higher_id_source, higher_id_value),
        ],
    )
    assert higher_id_source.id > lower_id_source.id

    values = _load_regressor_values(target_sensor, regressor_sensor)
    assert higher_id_value in values.values
    assert lower_id_value not in values.values


def test_load_data_all_beliefs_determinizes_probabilistic_regressors_per_source(
    setup_fresh_test_forecast_data,
    fresh_db,
):
    """Probabilistic regressor beliefs are reduced to their median before precedence."""
    target_sensor = setup_fresh_test_forecast_data["solar-sensor"]
    regressor_sensor = setup_fresh_test_forecast_data["irradiance-sensor"]
    source_a = DataSource(name="probabilistic-regressor-source-a", type="forecaster")
    source_b = DataSource(name="probabilistic-regressor-source-b", type="forecaster")
    source_values = [
        (source_a, [(0.1, -111.0), (0.5, -222.0), (0.9, -333.0)]),
        (source_b, [(0.1, -444.0), (0.5, -555.0), (0.9, -666.0)]),
    ]
    fresh_db.session.add_all([source_a, source_b])
    fresh_db.session.add_all(
        [
            TimedBelief(
                sensor=regressor_sensor,
                event_start=as_server_time(datetime(2025, 1, 2)),
                event_value=value,
                belief_horizon=timedelta(hours=6),
                source=source,
                cumulative_probability=cumulative_probability,
            )
            for source, probability_values in source_values
            for cumulative_probability, value in probability_values
        ]
    )
    fresh_db.session.commit()

    values = _load_regressor_values(
        target_sensor,
        SensorReference(sensor=regressor_sensor, sources=[source_b, source_a]),
    )

    assert -555.0 in values.values
    assert not {-111.0, -222.0, -333.0, -444.0, -666.0}.intersection(values.values)


def _autoregressive_pipeline(target_sensor: Sensor) -> BasePipeline:
    """A pipeline whose target sensor is also its own past regressor."""
    return BasePipeline(
        target_sensor=target_sensor,
        future_regressors=[],
        past_regressors=[target_sensor],
        n_steps_to_predict=1,
        max_forecast_horizon=1,
        forecast_frequency=1,
        event_starts_after=as_server_time(datetime(2025, 1, 1)),
        event_ends_before=as_server_time(datetime(2025, 1, 3)),
    )


def _add_forecaster_belief(db, sensor: Sensor, value: float) -> None:
    """Record a belief from a forecaster, which the target data should not contain."""
    forecaster_source = DataSource(name="forecaster-on-target", type="forecaster")
    db.session.add(forecaster_source)
    db.session.add(
        TimedBelief(
            sensor=sensor,
            event_start=as_server_time(datetime(2025, 1, 2)),
            event_value=value,
            belief_horizon=timedelta(hours=6),
            source=forecaster_source,
        )
    )
    db.session.commit()


def test_load_data_all_beliefs_derives_target_data_from_reused_query(
    setup_fresh_test_forecast_data,
    fresh_db,
    monkeypatch,
):
    """Sharing one query between the target and its past regressor changes no loaded value."""
    target_sensor = setup_fresh_test_forecast_data["solar-sensor"]
    forecast_value = -999.0
    _add_forecaster_belief(fresh_db, target_sensor, forecast_value)

    pipeline = _autoregressive_pipeline(target_sensor)
    loaded_data = pipeline.load_data_all_beliefs()

    # Disable the query reuse, by making every planned search look unique.
    unique_keys = itertools.count()
    monkeypatch.setattr(
        pipelines_base, "_belief_search_key", lambda search: next(unique_keys)
    )
    separately_loaded_data = _autoregressive_pipeline(
        target_sensor
    ).load_data_all_beliefs()

    pd.testing.assert_frame_equal(loaded_data, separately_loaded_data)

    # The two entries do differ, so the comparison above is not between two identical columns.
    past_regressor = pipeline.past_regressors[0]
    assert forecast_value in loaded_data[past_regressor].values
    assert forecast_value not in loaded_data[pipeline.target].values
    assert loaded_data[pipeline.target].notna().any()


def test_load_data_all_beliefs_queries_each_sensor_once(
    setup_fresh_test_forecast_data,
    fresh_db,
    monkeypatch,
):
    """A sensor that is both target and past regressor is queried once, not twice."""
    target_sensor = setup_fresh_test_forecast_data["solar-sensor"]
    _add_forecaster_belief(fresh_db, target_sensor, -999.0)

    searched_sensor_ids = []
    search_beliefs = Sensor.search_beliefs

    def counting_search_beliefs(self, *args, **kwargs):
        searched_sensor_ids.append(self.id)
        return search_beliefs(self, *args, **kwargs)

    monkeypatch.setattr(Sensor, "search_beliefs", counting_search_beliefs)

    _autoregressive_pipeline(target_sensor).load_data_all_beliefs()

    assert searched_sensor_ids == [target_sensor.id]


def test_load_data_all_beliefs_shares_a_query_between_differently_ordered_source_lists(
    setup_fresh_test_forecast_data,
    fresh_db,
):
    """Two regressors that select the same sources in a different order share one query."""
    target_sensor = setup_fresh_test_forecast_data["solar-sensor"]
    regressor_sensor = setup_fresh_test_forecast_data["irradiance-sensor"]
    source_a = DataSource(name="ordered-source-a", type="forecaster")
    source_b = DataSource(name="ordered-source-b", type="forecaster")
    value_a = -111.0
    value_b = -222.0
    fresh_db.session.add_all([source_a, source_b])
    _add_colliding_beliefs(
        fresh_db, regressor_sensor, [(source_a, value_a), (source_b, value_b)]
    )

    searched_sensor_ids = []
    search_beliefs = Sensor.search_beliefs

    def counting_search_beliefs(self, *args, **kwargs):
        searched_sensor_ids.append(self.id)
        return search_beliefs(self, *args, **kwargs)

    monkeypatched = pytest.MonkeyPatch()
    monkeypatched.setattr(Sensor, "search_beliefs", counting_search_beliefs)
    try:
        pipeline = BasePipeline(
            target_sensor=target_sensor,
            future_regressors=[],
            past_regressors=[
                SensorReference(sensor=regressor_sensor, sources=[source_a, source_b]),
                SensorReference(sensor=regressor_sensor, sources=[source_b, source_a]),
            ],
            n_steps_to_predict=1,
            max_forecast_horizon=1,
            forecast_frequency=1,
            event_starts_after=as_server_time(datetime(2025, 1, 1)),
            event_ends_before=as_server_time(datetime(2025, 1, 3)),
        )
        loaded_data = pipeline.load_data_all_beliefs()
    finally:
        monkeypatched.undo()

    assert sorted(searched_sensor_ids) == sorted(
        [regressor_sensor.id, target_sensor.id]
    )

    # Sharing one frame does not cost the two regressors their own source precedence.
    first, second = pipeline.past_regressors
    assert value_a in loaded_data[first].values
    assert value_b not in loaded_data[first].values
    assert value_b in loaded_data[second].values
    assert value_a not in loaded_data[second].values


def test_train_predict_job_parameters_payload_preserves_plain_fields(
    setup_fresh_test_forecast_data,
):
    sensor = setup_fresh_test_forecast_data["solar-sensor"]
    sensor_to_save = setup_fresh_test_forecast_data["solar-sensor-1"]
    parameters = {
        "sensor": sensor,
        "sensor_to_save": sensor_to_save,
        "model_save_dir": "flexmeasures/data/models/forecasting/artifacts/models",
        "plain_future_parameter": {"labels": ["expected", "preserved"]},
    }

    payload = _make_job_parameters_payload(parameters)

    assert "sensor" not in payload
    assert "sensor_to_save" not in payload
    assert payload["sensor_id"] == sensor.id
    assert payload["sensor_to_save_id"] == sensor_to_save.id
    assert payload["plain_future_parameter"] == parameters["plain_future_parameter"]

    restored_parameters = _load_job_parameters_payload(payload)

    assert restored_parameters["sensor"] == sensor
    assert restored_parameters["sensor_to_save"] == sensor_to_save
    assert (
        restored_parameters["plain_future_parameter"]
        == parameters["plain_future_parameter"]
    )


def test_train_predict_job_payload_rejects_unexpected_orm_objects(
    setup_fresh_test_forecast_data,
):
    sensor = setup_fresh_test_forecast_data["solar-sensor"]

    with pytest.raises(ValueError, match="payload.unexpected_sensor.*Sensor"):
        _make_job_config_payload(
            {
                "future_regressors": [],
                "past_regressors": [],
                "unexpected_sensor": sensor,
            }
        )

    with pytest.raises(ValueError, match="payload.unexpected_sensor.*Sensor"):
        _make_job_parameters_payload(
            {
                "sensor": sensor,
                "unexpected_sensor": sensor,
            }
        )


def test_custom_lgbm_falls_back_when_daily_lag_is_under_sampled():
    """Short histories should drop daily lags only where they are under-sampled."""
    under_sampled_model = CustomLGBM(
        max_forecast_horizon=192,
        probabilistic=False,
        seasonal_lags_steps=[96, 1, 24],
        training_sample_count=288,
    )
    assert under_sampled_model.seasonal_lags_steps == [96, 1, 24]
    assert under_sampled_model.models[0].lags["target"] == [
        -97,
        -96,
        -25,
        -24,
        -2,
        -1,
    ]
    assert under_sampled_model.models[48].lags["target"] == [
        -49,
        -48,
        -25,
        -24,
        -2,
        -1,
    ]
    assert under_sampled_model.models[-1].lags["target"] == [-1]

    sufficiently_sampled_model = CustomLGBM(
        max_forecast_horizon=192,
        probabilistic=False,
        seasonal_lags_steps=[96, 1, 24],
        training_sample_count=384,
    )
    assert sufficiently_sampled_model.seasonal_lags_steps == [96, 1, 24]
    assert sufficiently_sampled_model.models[-1].lags["target"] == [-1]


def test_custom_lgbm_rejects_invalid_lag_steps():
    with pytest.raises(ValueError, match="seasonal_lags_steps values"):
        CustomLGBM(
            max_forecast_horizon=1,
            probabilistic=False,
            seasonal_lags_steps=[24, 0],
        )

    with pytest.raises(NotEnoughDataException, match="Not enough training data"):
        CustomLGBM(
            max_forecast_horizon=2,
            probabilistic=False,
            seasonal_lags_steps=[24],
            training_sample_count=2,
        )


def test_derive_daily_lag_steps_requires_divisible_resolution(caplog):
    assert derive_daily_lag_steps(timedelta(minutes=15)) == 96

    with caplog.at_level(logging.WARNING):
        assert derive_daily_lag_steps(timedelta(minutes=35)) == 24

    assert any(
        "does not evenly divide one day" in message for message in caplog.messages
    )


def _input_sensor_stub(unit: str = "kW", resolution: timedelta = timedelta(hours=1)):
    """A stand-in for a sensor, carrying just what the filling step reads off one."""
    return type(
        "SensorStub",
        (),
        {"name": "meter", "id": 7, "unit": unit, "event_resolution": resolution},
    )()


def _fill_one_input(sensor_or_reference, values, unit: str = "kW"):
    """Run the filling step over a single input column, returning its values."""
    index = pd.date_range("2025-01-01", periods=len(values), freq="h")
    df = pd.DataFrame({"event_start": index, "meter": values})

    pipeline = BasePipeline.__new__(BasePipeline)
    pipeline.missing_threshold = 1.0
    pipeline.target_sensor = _input_sensor_stub(unit=unit)

    filled = BasePipeline.detect_and_fill_missing_values(
        pipeline,
        df=df,
        sensors=[sensor_or_reference],
        sensor_names=["meter"],
        start=index[0].tz_localize("UTC"),
        end=index[-1].tz_localize("UTC"),
    )
    return filled.values().ravel()


def test_input_bounds_clean_a_regressor_after_its_gaps_are_filled():
    """A spike is clipped, a near-zero reading is snapped, and the filled gap is bounded too."""
    sensor = _input_sensor_stub()
    reference = SensorReference(
        sensor=sensor,
        lower="0 kW",
        upper="20 kW",
        snap={"0 kW": ["0 kW", "0.5 kW"]},
    )

    bounded = _fill_one_input(reference, [-5.0, 0.3, 99.0, np.nan, 4.0])

    # The gap interpolates between 99 and 4 to 51.5 before being clipped back to the upper bound,
    # because bounding deliberately runs after filling.
    np.testing.assert_allclose(bounded, [0.0, 0.0, 20.0, 20.0, 4.0])


def test_input_bounds_leave_an_unbounded_regressor_alone():
    """Without bounds, the same readings survive untouched, spike and all."""
    sensor = _input_sensor_stub()

    plain = _fill_one_input(sensor, [-5.0, 0.3, 99.0, np.nan, 4.0])
    unbounded_reference = _fill_one_input(
        SensorReference(sensor=sensor), [-5.0, 0.3, 99.0, np.nan, 4.0]
    )

    np.testing.assert_allclose(plain, [-5.0, 0.3, 99.0, 51.5, 4.0])
    np.testing.assert_allclose(unbounded_reference, [-5.0, 0.3, 99.0, 51.5, 4.0])


def test_input_bounds_are_read_in_the_regressors_own_unit():
    """A regressor recording watts reads a bound given in kilowatts as watts, not as the target's unit."""
    sensor = _input_sensor_stub(unit="W")
    reference = SensorReference(sensor=sensor, lower="0.02 kW")

    # The target sensor is in kW, so a bound read in the target's unit would clip at 0.02 instead.
    bounded = _fill_one_input(reference, [5.0, 50.0], unit="kW")

    np.testing.assert_allclose(bounded, [20.0, 50.0])


def test_input_bounds_reject_a_unit_the_regressor_cannot_take():
    sensor = _input_sensor_stub(unit="kW")
    reference = SensorReference(sensor=sensor, lower="5 EUR")

    with pytest.raises(ValueError, match="bounds on sensor meter"):
        _fill_one_input(reference, [1.0, 2.0])


def test_filling_gives_each_regressor_exactly_one_component():
    """Two regressors must reach the model as two components, not as four."""
    index = pd.date_range("2025-01-01", periods=3, freq="h")
    df = pd.DataFrame(
        {
            "event_start": index,
            "meter-a": [1.0, 2.0, 3.0],
            "meter-b": [10.0, 20.0, 30.0],
        }
    )

    pipeline = BasePipeline.__new__(BasePipeline)
    pipeline.missing_threshold = 1.0
    pipeline.target_sensor = _input_sensor_stub()

    filled = BasePipeline.detect_and_fill_missing_values(
        pipeline,
        df=df,
        sensors=[_input_sensor_stub(), _input_sensor_stub()],
        sensor_names=["meter-a", "meter-b"],
        start=index[0].tz_localize("UTC"),
        end=index[-1].tz_localize("UTC"),
    )

    assert list(filled.components) == ["meter-a", "meter-b"]
    np.testing.assert_allclose(filled.values(), [[1.0, 10.0], [2.0, 20.0], [3.0, 30.0]])


def test_probabilistic_forecasts_keep_their_quantile_labels_across_horizons(app):
    """Each forecast value is saved with the quantile it was predicted for, at every horizon.

    The frame holds one row per viewpoint and quantile, and is expanded into one copy per horizon,
    so the labels have to cycle through the rows once per horizon rather than repeat each row's label in a block.
    With a single row the two orders agree, which is why this test needs several viewpoints and quantiles.
    """
    resolution = timedelta(hours=1)
    sensor = Sensor(name="demand", event_resolution=resolution, generic_asset_id=1)
    sensor.id = 1
    quantiles = [0.1, 0.5, 0.9]
    n_viewpoints, horizon = 2, 3
    rows = []
    for viewpoint in range(n_viewpoints):
        moment = datetime(2025, 1, 1) + viewpoint * resolution
        for q in quantiles:
            # Each value says which quantile and horizon it belongs to, so a misplaced label shows.
            rows.append(
                {
                    "event_start": moment,
                    "belief_time": moment,
                    "demand (ID: 1)_target": 0.0,
                    "component": f"demand_{q}",
                    **{f"{h}h": 100 * q + h for h in range(1, horizon + 1)},
                }
            )
    data = pd.DataFrame(rows).set_index(
        ["event_start", "belief_time", "demand (ID: 1)_target", "component"]
    )

    bdf = data_to_bdf(
        data=data,
        horizon=horizon,
        probabilistic=True,
        target_sensor=sensor,
        sensor_to_save=sensor,
        data_source=DataSource(name="test forecaster", type="forecaster"),
        refresh_source=False,
    )

    df = bdf.reset_index()
    steps_ahead = (df["event_start"] - df["belief_time"]) / resolution
    assert len(df) == n_viewpoints * len(quantiles) * horizon
    np.testing.assert_allclose(
        df["event_value"], 100 * df["cumulative_probability"] + steps_ahead
    )


def test_forecast_post_processing_clips_and_snaps_values():
    df = pd.DataFrame(
        {
            "1h": [-2.0, 2.0, 8.5, 11.5, 21.0],
            "2h": [0.5, 3.5, 10.5, 12.5, 25.0],
        }
    )

    processed = apply_forecast_post_processing(
        data=df,
        horizon=2,
        config={
            "lower": "0 kW",
            "snap": {
                "0 kW": ["0 kW", "4 kW"],
                "8 kW": ["8 kW", "11 kW"],
                "12 kW": ["11 kW", "12 kW"],
            },
            "upper": "20 kW",
        },
        sensor_unit="kW",
    )

    pd.testing.assert_frame_equal(
        processed,
        pd.DataFrame(
            {
                "1h": [0.0, 0.0, 8.0, 12.0, 20.0],
                "2h": [0.0, 0.0, 8.0, 12.5, 20.0],
            }
        ),
    )


def test_forecast_post_processing_interprets_unitless_values_in_sensor_unit():
    df = pd.DataFrame({"1h": [0.5, 1.3, 2.5]})

    processed = apply_forecast_post_processing(
        data=df,
        horizon=1,
        config={
            "lower": 1,
            "snap": {"1500 W": ["1.2 kW", "1.8 kW"]},
            "upper": "2 kW",
        },
        sensor_unit="kW",
    )

    pd.testing.assert_frame_equal(
        processed,
        pd.DataFrame({"1h": [1.0, 1.5, 2.0]}),
    )


def test_forecast_post_processing_interprets_unitless_snap_in_sensor_unit():
    df = pd.DataFrame({"1h": [0.5, 2.5, 5.0]})

    processed = apply_forecast_post_processing(
        data=df,
        horizon=1,
        config={"snap": {"0": [0, 4]}},
        sensor_unit="kW",
    )

    pd.testing.assert_frame_equal(
        processed,
        pd.DataFrame({"1h": [0.0, 0.0, 5.0]}),
    )


def test_forecast_post_processing_converts_snap_units_to_sensor_unit():
    df = pd.DataFrame({"1h": [1.1, 1.5, 1.9]})

    processed = apply_forecast_post_processing(
        data=df,
        horizon=1,
        config={"snap": {"1200 W": ["1200 W", "1800 W"]}},
        sensor_unit="kW",
    )

    pd.testing.assert_frame_equal(
        processed,
        pd.DataFrame({"1h": [1.1, 1.2, 1.9]}),
    )


def test_forecast_post_processing_snap_bounds_are_half_open():
    """The first bound is inclusive, the second exclusive: [first, second)."""
    df = pd.DataFrame({"1h": [0.0, 2.0, 4.0]})

    processed = apply_forecast_post_processing(
        data=df,
        horizon=1,
        config={"snap": {"0 kW": ["0 kW", "4 kW"]}},
        sensor_unit="kW",
    )

    # 0 is included and snaps to 0; 4 is excluded and is left untouched.
    pd.testing.assert_frame_equal(
        processed,
        pd.DataFrame({"1h": [0.0, 0.0, 4.0]}),
    )


def test_forecast_post_processing_reversed_snap_bounds_close_the_upper_side():
    """Listing bounds in reverse order snaps the closed side: (second, first]."""
    df = pd.DataFrame({"1h": [4.0, 7.0, 10.0]})

    processed = apply_forecast_post_processing(
        data=df,
        horizon=1,
        config={"snap": {"10 kW": ["10 kW", "4 kW"]}},
        sensor_unit="kW",
    )

    # 4 is excluded, 10 is included; both 7 and 10 snap up to 10.
    pd.testing.assert_frame_equal(
        processed,
        pd.DataFrame({"1h": [4.0, 10.0, 10.0]}),
    )


def test_forecast_post_processing_adjacent_intervals_share_a_boundary_unambiguously():
    """A value on a shared boundary belongs to the interval that opens at it."""
    df = pd.DataFrame({"1h": [3.0, 4.0, 9.0]})

    processed = apply_forecast_post_processing(
        data=df,
        horizon=1,
        config={
            "snap": {
                "0 kW": ["0 kW", "4 kW"],
                "10 kW": ["4 kW", "10 kW"],
            }
        },
        sensor_unit="kW",
    )

    # 3 -> 0 ([0, 4)), 4 -> 10 ([4, 10)), 9 -> 10 ([4, 10)).
    pd.testing.assert_frame_equal(
        processed,
        pd.DataFrame({"1h": [0.0, 10.0, 10.0]}),
    )


def test_forecast_post_processing_clip_takes_precedence_over_snap():
    """A snap target outside the clip bounds is still clipped back into range."""
    df = pd.DataFrame({"1h": [-3.0]})

    processed = apply_forecast_post_processing(
        data=df,
        horizon=1,
        config={"lower": "0 kW", "snap": {"-5 kW": ["-5 kW", "-1 kW"]}},
        sensor_unit="kW",
    )

    # -3 snaps to -5, which is then clipped up to the lower bound of 0.
    pd.testing.assert_frame_equal(
        processed,
        pd.DataFrame({"1h": [0.0]}),
    )


def test_forecast_post_processing_rejects_inconsistent_bounds():
    df = pd.DataFrame({"1h": [1.0]})

    with pytest.raises(ValueError, match="lower bound cannot be greater"):
        apply_forecast_post_processing(
            data=df,
            horizon=1,
            config={"lower": "2 kW", "upper": "1 kW"},
            sensor_unit="kW",
        )


def test_forecast_post_processing_allows_snap_target_inside_the_interval():
    """The snap target may lie inside the interval, not only on a bound."""
    df = pd.DataFrame({"1h": [0.5, 3.9, 4.0]})

    processed = apply_forecast_post_processing(
        data=df,
        horizon=1,
        config={"snap": {"2 kW": ["0 kW", "4 kW"]}},
        sensor_unit="kW",
    )

    # Everything in [0, 4) collapses to the interior target 2; 4 is excluded.
    pd.testing.assert_frame_equal(
        processed,
        pd.DataFrame({"1h": [2.0, 2.0, 4.0]}),
    )


def test_forecast_post_processing_rejects_snap_target_outside_the_interval():
    df = pd.DataFrame({"1h": [1.0]})

    with pytest.raises(ValueError, match="snap target must lie within its interval"):
        apply_forecast_post_processing(
            data=df,
            horizon=1,
            config={"snap": {"11 kW": ["13 kW", "15 kW"]}},
            sensor_unit="kW",
        )


def test_forecast_post_processing_rejects_incompatible_units():
    df = pd.DataFrame({"1h": [1.0]})

    with pytest.raises(ValueError, match="Could not convert"):
        apply_forecast_post_processing(
            data=df,
            horizon=1,
            config={"lower": "5 m"},
            sensor_unit="kW",
        )


@pytest.mark.parametrize(
    ["config", "params", "as_job", "expected_error"],
    [
        (
            {
                # "model": "CustomLGBM",
                "train-start": "2025-01-01T00:00+02:00",
                "train-period": "P2D",
                "retrain-frequency": "P0D",  # 0 days is expected to fail
            },
            {
                "sensor": "solar-sensor",
                "output-path": None,
                "end": "2025-01-03T00:00+02:00",
                "sensor-to-save": None,
                "start": "2025-01-02T00:00+02:00",
                "max-forecast-horizon": "PT1H",
                "forecast-frequency": "PT1H",
                "probabilistic": False,
            },
            False,
            (ValidationError, "retrain-frequency must be at least 1 hour"),
        ),
        (
            {
                # "model": "CustomLGBM",
                "future-regressors": ["irradiance-sensor"],
                "train-start": "2025-01-01T00:00+02:00",
            },
            {
                "sensor": "solar-sensor",
                "output-path": None,
                "start": "2025-01-08T00:00+02:00",  # start coincides with end of available data in sensor
                "end": "2025-01-09T00:00+02:00",
                "sensor-to-save": None,
                "max-forecast-horizon": "PT1H",
                "forecast-frequency": "PT24H",  # 1 cycle and 1 viewpoint
                "probabilistic": False,
            },
            True,
            None,
        ),
        (
            {
                # "model": "CustomLGBM",
                "future-regressors": ["irradiance-sensor"],
                "train-start": "2025-01-01T00:00+02:00",
                "retrain-frequency": "PT12H",
            },
            {
                "sensor": "solar-sensor",
                "output-path": None,
                "start": "2025-01-08T00:00+02:00",  # start coincides with end of available data in sensor
                "end": "2025-01-09T00:00+02:00",
                "sensor-to-save": None,
                "max-forecast-horizon": "PT1H",
                "forecast-frequency": "PT12H",  # 2 cycles and 2 viewpoints
                "probabilistic": False,
            },
            True,
            None,
        ),
        (
            {
                # "model": "CustomLGBM",
                "future-regressors": ["irradiance-sensor"],
                # "train-start": "2025-01-01T00:00+02:00",  # without a start date, max-training-period takes over
                "max-training-period": "P7D",
            },
            {
                "sensor": "solar-sensor",
                "output-path": None,
                "start": "2025-01-08T00:00+02:00",  # start coincides with end of available data in sensor
                "end": "2025-01-09T00:00+02:00",
                "sensor-to-save": None,
                "max-forecast-horizon": "PT1H",
                "forecast-frequency": "PT24H",  # 1 cycle and 1 viewpoint
                "probabilistic": False,
            },
            False,
            None,
        ),
        (
            {
                # "model": "CustomLGBM",
                "past-regressors": ["irradiance-sensor"],
                "future-regressors": ["irradiance-sensor"],
                "train-start": "2025-01-01T00:00+02:00",
            },
            {  # Test: duplicate sensor names in past and future regressors
                "sensor": "solar-sensor",
                "output-path": None,
                "start": "2025-01-08T00:00+02:00",
                "end": "2025-01-09T00:00+02:00",
                "sensor-to-save": None,
                "max-forecast-horizon": "PT1H",
                "forecast-frequency": "PT24H",
                "probabilistic": False,
            },
            False,
            None,
        ),
        (
            {
                # "model": "CustomLGBM",
                "future-regressors": ["irradiance-sensor", "solar-sensor-1"],
                "train-start": "2025-01-01T00:00+02:00",
            },
            {
                "sensor": "solar-sensor",
                "output-path": None,
                "start": "2025-01-08T00:00+02:00",
                "end": "2025-01-09T00:00+02:00",
                "sensor-to-save": None,
                "max-forecast-horizon": "PT1H",
                "forecast-frequency": "PT24H",
                "probabilistic": False,
            },
            False,
            None,
        ),
        (
            {
                # "model": "CustomLGBM",
                "past-regressors": ["irradiance-sensor", "solar-sensor-1"],
                "train-start": "2025-01-01T00:00+02:00",
            },
            {
                "sensor": "solar-sensor",
                "output-path": None,
                "start": "2025-01-08T00:00+02:00",
                "end": "2025-01-09T00:00+02:00",
                "sensor-to-save": None,
                "max-forecast-horizon": "PT1H",
                "forecast-frequency": "PT24H",
                "probabilistic": False,
            },
            False,
            None,
        ),
        (
            {
                # "model": "CustomLGBM",
                "regressors": ["irradiance-sensor", "solar-sensor-1"],
                "train-start": "2025-01-01T00:00+02:00",
            },
            {
                "sensor": "solar-sensor",
                "output-path": None,
                "start": "2025-01-08T00:00+02:00",
                "end": "2025-01-09T00:00+02:00",
                "sensor-to-save": None,
                "max-forecast-horizon": "PT1H",
                "forecast-frequency": "PT24H",
                "probabilistic": False,
            },
            False,
            None,
        ),
        (
            {
                # "model": "CustomLGBM",
                "future-regressors": ["irradiance-sensor"],
                "retrain-frequency": "P1D",
                "train-start": "2025-01-01T00:00+02:00",
                "train-period": "P2D",
            },
            {
                "sensor": "solar-sensor",
                "output-path": None,
                "end": "2025-01-03T00:00+02:00",
                "sensor-to-save": None,
                "start": "2025-01-02T00:00+02:00",
                "max-forecast-horizon": "PT1H",
                "forecast-frequency": "PT24H",
                "probabilistic": False,
            },
            False,
            None,
        ),
    ],
)
def test_train_predict_pipeline(  # noqa: C901
    app,
    setup_fresh_test_forecast_data,
    config,  # config passed to the Forecaster
    params,  # parameters passed to the compute method of the Forecaster
    as_job: bool,
    expected_error: bool | tuple[type[BaseException], str],
):
    sensor = setup_fresh_test_forecast_data[params["sensor"]]
    params["sensor"] = sensor.id

    past_regressors = [
        setup_fresh_test_forecast_data[regressor_name]
        for regressor_name in config.get("past-regressors", [])
    ]
    future_regressors = [
        setup_fresh_test_forecast_data[regressor_name]
        for regressor_name in config.get("future-regressors", [])
    ]
    config_regressors = [
        setup_fresh_test_forecast_data[regressor_name]
        for regressor_name in config.get("regressors", [])
    ]
    regressors = [
        setup_fresh_test_forecast_data[regressor_name]
        for regressor_name in params.get("regressors", [])
    ]

    if config.get("past-regressors"):
        config["past-regressors"] = [regressor.id for regressor in past_regressors]

    if config.get("future-regressors"):
        config["future-regressors"] = [regressor.id for regressor in future_regressors]

    if config.get("regressors"):
        config["regressors"] = [regressor.id for regressor in config_regressors]

    if params.get("regressors"):
        params["regressors"] = [regressor.id for regressor in regressors]

    if expected_error:
        with pytest.raises(expected_error[0]) as e_info:
            pipeline = TrainPredictPipeline(config=config)
            pipeline.compute(parameters=params)
        assert expected_error[1] in str(e_info)
    else:
        pipeline = TrainPredictPipeline(config=config)
        pipeline_returns = pipeline.compute(parameters=params, as_job=as_job)

        # Check pipeline properties
        for attr in ("model",):
            if config.get(attr):
                assert hasattr(pipeline, attr)

        if as_job:
            queued_job = app.queues["forecasting"].fetch_job(pipeline_returns["job_id"])
            assert queued_job is not None
            if not queued_job.dependency_ids:
                queued_cycle_job_ids = [queued_job.id]
            else:
                queued_cycle_job_ids = queued_job.kwargs.get("cycle_job_ids", [])

            for job_id in queued_cycle_job_ids:
                queued_cycle_job = app.queues["forecasting"].fetch_job(job_id)
                assert queued_cycle_job is not None
                assert queued_cycle_job.func == run_train_predict_cycle_job
                assert not _contains_orm_instance(queued_cycle_job.kwargs)
                assert isinstance(
                    queued_cycle_job.kwargs["parameters"]["sensor_id"], int
                )
                assert isinstance(
                    queued_cycle_job.kwargs["parameters"]["sensor_to_save_id"], int
                )
                assert all(
                    isinstance(sensor_id, int)
                    for sensor_id in queued_cycle_job.kwargs["config"][
                        "future_regressor_ids"
                    ]
                )
                assert all(
                    isinstance(sensor_id, int)
                    for sensor_id in queued_cycle_job.kwargs["config"][
                        "past_regressor_ids"
                    ]
                )
                for timing_field in (
                    "predict_start",
                    "end_date",
                    "predict_period_in_hours",
                    "max_forecast_horizon",
                    "forecast_frequency",
                    "save_belief_time",
                    "m_viewpoints",
                ):
                    assert (
                        queued_cycle_job.kwargs["parameters"][timing_field]
                        == pipeline._parameters[timing_field]
                    )

            work_on_rq(
                app.queues["forecasting"], exc_handler=handle_forecasting_exception
            )

            # Fetch returned job
            job = app.queues["forecasting"].fetch_job(pipeline_returns["job_id"])

            assert (
                job is not None
            ), "a returned job should exist in the forecasting queue"

            if not job.dependency_ids:
                cycle_job_ids = [job.id]  # only one cycle job, no wrap-up job
            else:
                assert (
                    job.is_finished
                ), f"The wrap-up job should be finished, and not {job.get_status()}"
                cycle_job_ids = job.kwargs.get("cycle_job_ids", [])  # wrap-up job case

            finished_jobs = app.queues["forecasting"].finished_job_registry

            for job_id in cycle_job_ids:
                job = app.queues["forecasting"].fetch_job(job_id)
                assert job is not None, f"Job {job_id} should exist"
                assert (
                    job_id in finished_jobs
                ), f"Job {job_id} should be in the finished registry"

        forecasts = sensor.search_beliefs(
            source_types=["forecaster"], most_recent_beliefs_only=False
        )

        dg_params = pipeline._parameters  # parameters stored in the data generator
        m_viewpoints = (dg_params["end_date"] - dg_params["predict_start"]) / (
            dg_params["forecast_frequency"]
        )
        # 1 hour of forecasts is saved over 4 15-minute resolution events
        n_events_per_horizon = timedelta(hours=1) / dg_params["sensor"].event_resolution
        n_hourly_horizons = dg_params["max_forecast_horizon"] // timedelta(hours=1)
        # However many cycles there are, each viewpoint is forecast by one of them
        assert (
            len(forecasts) == m_viewpoints * n_hourly_horizons * n_events_per_horizon
        ), (
            f"we expect {n_events_per_horizon} event(s) per horizon, "
            f"{n_hourly_horizons} horizon(s), {m_viewpoints} viewpoint(s)"
        )
        assert (
            forecasts.lineage.number_of_belief_times == m_viewpoints
        ), f"we expect {m_viewpoints} viewpoints"
        source = forecasts.lineage.sources[0]
        assert "TrainPredictPipeline" in str(
            source
        ), "string representation of the Forecaster (DataSource) should mention the used model"

        if not as_job:
            # Sync case: pipeline returns a non-empty list
            assert (
                isinstance(pipeline_returns, list) and len(pipeline_returns) > 0
            ), "pipeline should return a non-empty list"
            assert all(
                isinstance(item, dict) for item in pipeline_returns
            ), "each item should be a dict"

            for pipeline_return in pipeline_returns:
                assert {"data", "sensor"}.issubset(
                    pipeline_return.keys()
                ), "returned dict should have data and sensor keys"
                assert (
                    pipeline_return["sensor"].id == dg_params["sensor_to_save"].id
                ), "returned sensor should match sensor that forecasts will be saved into"
                pd.testing.assert_frame_equal(
                    forecasts.sort_index(),
                    pipeline_return["data"].sort_index(),
                )

        # Check DataGenerator configuration stored under DataSource attributes
        data_generator_config = source.attributes["data_generator"]["config"]
        assert data_generator_config["model"] == "CustomLGBM"
        assert (
            "missing-threshold" in data_generator_config
        ), "data generator config should mention missing_threshold"
        for regressor in past_regressors:
            assert (
                regressor.id in data_generator_config["past-regressors"]
            ), f"data generator config should mention past regressor {regressor.name}"

        for regressor in future_regressors:
            assert (
                regressor.id in data_generator_config["future-regressors"]
            ), f"data generator config should mention future regressor {regressor.name}"
        for regressor in regressors:
            assert (
                regressor.id in data_generator_config["past-regressors"]
            ), f"data generator config should mention regressor {regressor.name} as a past regressor"
            assert (
                regressor.id in data_generator_config["future-regressors"]
            ), f"data generator config should mention regressor {regressor.name} as a future regressor"
        assert (
            "regressors" not in data_generator_config
        ), "(past and future) regressors should be stored under 'past_regressors' and 'future_regressors' instead"
        assert (
            "train-period" in data_generator_config
        ), "the training window should be stored under the name that remains"
        assert (
            "max-training-period" not in data_generator_config
        ), "the deprecated name should not be written back out"

        # Check DataGenerator parameters stored under DataSource attributes is empty
        assert "parameters" not in source.attributes["data_generator"]


@pytest.mark.parametrize(
    "duration, retrain_frequency, forecast_frequency, prior, viewpoints, n_cycles, resolution",
    [
        # Each cycle forecasts from its own viewpoint
        ("PT48H", "PT24H", "PT24H", None, [0, 24], 2, "PT1H"),
        # Several viewpoints per cycle
        ("PT48H", "PT24H", "PT12H", None, [0, 12, 24, 36], 2, "PT1H"),
        # The model is trained once, and used for both viewpoints
        ("PT48H", "PT48H", "PT24H", None, [0, 24], 1, "PT1H"),
        # A last, shorter cycle covers what is left
        ("PT60H", "PT24H", "PT24H", None, [0, 24, 48], 3, "PT1H"),
        # Retraining waits for the next viewpoint
        ("PT4H", "PT90M", "PT1H", None, [0, 1, 2, 3], 2, "PT1H"),
        # A prior dates the first viewpoint, and the others follow from there
        ("PT48H", "PT24H", "PT24H", -6, [-6, 18], 2, "PT1H"),
        # A period that is not a whole number of hours is covered up to its end
        ("PT2H30M", "PT1H", "PT30M", None, [0, 0.5, 1, 1.5, 2], 3, "PT15M"),
        # A period shorter than an hour
        ("PT30M", "PT1H", "PT30M", None, [0], 1, "PT15M"),
        # A sensor with a resolution of more than an hour
        ("PT48H", "PT24H", "PT24H", None, [0, 24], 2, "PT2H"),
    ],
)
@pytest.mark.parametrize("as_job", [False, True])
def test_retraining_within_the_predict_period(
    app,
    fresh_db,
    setup_fresh_test_forecast_data,
    clean_redis,
    monkeypatch,
    duration: str,
    retrain_frequency: str,
    forecast_frequency: str,
    prior: int | None,
    viewpoints: list[int],
    n_cycles: int,
    resolution: str,
    as_job: bool,
):
    """Each viewpoint is forecast once, up to the end of the predict period, whether or not the model is retrained in between.

    The viewpoints and the prior are in hours since the start of the predict period.
    """
    sensor = setup_fresh_test_forecast_data["solar-sensor"]
    sensor.event_resolution = pd.Timedelta(resolution).to_pytimedelta()
    fresh_db.session.commit()
    start = pd.Timestamp("2025-01-05T00:00+02:00")
    hour = pd.Timedelta(hours=1)
    end = start + pd.Timedelta(duration)
    parameters = {
        "sensor": sensor.id,
        "start": start.isoformat(),
        "duration": duration,
        "forecast-frequency": forecast_frequency,
    }
    if prior is not None:
        parameters["prior"] = (start + prior * hour).isoformat()

    # Look at what is handed over to be saved, as a forecast that repeats the one before is not saved again
    computed = []

    def save_and_record(bdf):
        computed.append(bdf)
        return save_forecast(bdf)

    monkeypatch.setattr(forecasting_service, "save_forecast", save_and_record)

    pipeline = TrainPredictPipeline(
        config={
            "train-start": "2025-01-01T00:00+02:00",
            "retrain-frequency": retrain_frequency,
        }
    )
    returned = pipeline.compute(parameters=parameters, as_job=as_job)
    if as_job:
        queue = app.queues["forecasting"]
        work_on_rq(queue, exc_handler=handle_forecasting_exception)
        job = queue.fetch_job(returned["job_id"])
        assert job.is_finished
        assert len(job.kwargs.get("cycle_job_ids", [job.id])) == n_cycles
    else:
        assert len(returned) == n_cycles

    assert len(computed) == n_cycles
    forecasts = pd.concat([pd.DataFrame(bdf.reset_index()) for bdf in computed])
    events_per_viewpoint = {
        (belief_time - start) / hour: list(events)
        for belief_time, events in forecasts.groupby("belief_time")["event_start"]
    }
    assert list(events_per_viewpoint) == viewpoints
    for viewpoint, events in events_per_viewpoint.items():
        first_event = start + (viewpoint - viewpoints[0]) * hour
        assert events == list(
            pd.date_range(
                first_event, end, freq=sensor.event_resolution, inclusive="left"
            )
        )


@pytest.mark.parametrize(
    "retrain_frequency, as_job",
    [
        # The model is trained again for each day
        ("PT24H", False),
        ("PT24H", True),
        # Each model is used for two days, so it has to be the same one in the separate runs
        ("PT48H", False),
    ],
)
@pytest.mark.parametrize("with_regressors", [False, True])
def test_prior_moves_along_with_each_viewpoint(
    app,
    fresh_db,
    setup_fresh_test_forecast_data,
    clean_redis,
    monkeypatch,
    retrain_frequency: str,
    as_job: bool,
    with_regressors: bool,
):
    """A run of 4 days with a prior gives the same forecasts as 4 runs of a day, each with its own prior.

    Every reading is recorded once it is over, and those of the last day before each viewpoint are corrected the next day.
    So each viewpoint sees other data than the one before, about the same events, too.
    """
    names = ["solar-sensor"]
    if with_regressors:
        names.append("irradiance-sensor")
    sensors = [setup_fresh_test_forecast_data[name] for name in names]
    hour = pd.Timedelta(hours=1)
    day = pd.Timedelta(days=1)
    start = pd.Timestamp("2025-01-08T00:00+00:00")
    source = DataSource(name="late meter", type="demo script")
    fresh_db.session.add(source)
    for n, sensor in enumerate(sensors):
        fresh_db.session.execute(
            sa_delete(TimedBelief).where(TimedBelief.sensor_id == sensor.id)
        )
        for i, event_start in enumerate(
            pd.date_range(start - 7 * day, start + 4 * day, freq=hour, inclusive="left")
        ):
            value = 100 + 50 * np.sin(i / 24 * 2 * np.pi) + (i * 7 + n) % 11
            for error, delay in ((20 + i % 5, hour), (0, day)):
                fresh_db.session.add(
                    TimedBelief(
                        sensor=sensor,
                        source=source,
                        event_start=event_start,
                        belief_time=event_start + delay,
                        event_value=value + error,
                    )
                )
    fresh_db.session.commit()

    computed = []

    def record(bdf):
        computed.append(pd.DataFrame(bdf.reset_index()))
        return len(bdf)

    monkeypatch.setattr(forecasting_service, "save_forecast", record)

    def forecast(first_day: int, n_days: int, as_job: bool = False) -> pd.Series:
        """Forecast each of the given days, from 6 hours before it."""
        first = start + first_day * day
        config = {
            "train-start": (start - 7 * day).isoformat(),
            "retrain-frequency": retrain_frequency,
        }
        if with_regressors:
            config["regressors"] = [sensors[1].id]
        computed.clear()
        TrainPredictPipeline(config=config).compute(
            parameters={
                "sensor": sensors[0].id,
                "start": first.isoformat(),
                "end": (first + n_days * day).isoformat(),
                "max-forecast-horizon": "PT24H",
                "forecast-frequency": "PT24H",
                "prior": (first - 6 * hour).isoformat(),
            },
            as_job=as_job,
        )
        if as_job:
            work_on_rq(
                app.queues["forecasting"], exc_handler=handle_forecasting_exception
            )
        return (
            pd.concat(computed)
            .set_index(["belief_time", "event_start"])["event_value"]
            .sort_index()
        )

    days_per_model = pd.Timedelta(retrain_frequency) // day
    if days_per_model > 1:
        # Let each separate run use the model of the cycle that its day belongs to
        models = []
        run = TrainPipeline.run

        def keep_model(self, *args, **kwargs):
            models.append(run(self, *args, **kwargs))
            return models[-1]

        monkeypatch.setattr(TrainPipeline, "run", keep_model)

    in_one_run = forecast(0, 4, as_job=as_job)

    separately = []
    for i in range(4):
        if days_per_model > 1:
            model = models[i // days_per_model]
            monkeypatch.setattr(TrainPipeline, "run", lambda self, **kwargs: model)
        separately.append(forecast(i, 1))

    assert len(in_one_run) == 4 * 24
    pd.testing.assert_series_equal(in_one_run, pd.concat(separately).sort_index())


# Test that missing data logging works and raises NotEnoughDataException when threshold exceeded
@pytest.mark.parametrize(
    ["config", "params"],
    [  # Target sensor has missing data
        (
            {
                # "model": "CustomLGBM",
                "missing-threshold": "0.0",
                "train-start": "2025-01-01T00:00+02:00",
            },
            {
                "sensor": "solar-sensor",
                "output-path": None,
                "end": "2025-01-30T00:00+02:00",
                "sensor-to-save": None,
                "start": "2025-01-25T00:00+02:00",
                "max-forecast-horizon": "PT1H",
                "forecast-frequency": "PT1H",
                "probabilistic": False,
            },
        ),
        # Empty forecasts in sensor passed as future regressor.
        (
            {
                # "model": "CustomLGBM",
                "future-regressors": ["irradiance-sensor"],
                "missing-threshold": "0.0",
                "train-start": "2025-01-01T00:00+02:00",
            },
            {
                "sensor": "solar-sensor",
                "output-path": None,
                "end": "2025-01-30T00:00+02:00",
                "sensor-to-save": None,
                "start": "2025-01-25T00:00+02:00",
                "max-forecast-horizon": "PT1H",
                "forecast-frequency": "PT1H",
                "probabilistic": False,
            },
        ),
    ],
)
def test_missing_data_logs_warning(
    setup_fresh_test_forecast_data_with_missing_data,
    config,
    params,
    caplog,
):
    """
    Verify that a NotEnoughDataException is raised (wrapping a ValueError)
    """
    sensor = setup_fresh_test_forecast_data_with_missing_data[params["sensor"]]
    params["sensor"] = sensor.id

    past_regressors = [
        setup_fresh_test_forecast_data_with_missing_data[reg]
        for reg in params.get("past_regressors", [])
    ]
    future_regressors = [
        setup_fresh_test_forecast_data_with_missing_data[reg]
        for reg in params.get("future_regressors", [])
    ]
    regressors = [
        setup_fresh_test_forecast_data_with_missing_data[reg]
        for reg in params.get("regressors", [])
    ]
    config["missing-threshold"] = float(config.get("missing-threshold"))
    if config.get("past-regressors"):
        config["past-regressors"] = [r.id for r in past_regressors]
    if config.get("future-regressors"):
        config["future-regressors"] = [r.id for r in future_regressors]
    if params.get("regressors"):
        params["regressors"] = [r.id for r in regressors]

    pipeline = TrainPredictPipeline(config=config)
    # Expect ValueError when missing data exceeds threshold
    with pytest.raises(NotEnoughDataException) as excinfo:
        pipeline.compute(parameters=params)
    assert "missing values" in str(
        excinfo.value
    ), "Expected NotEnoughDataException for missing data threshold"


def test_train_predict_pipeline_wraps_darts_value_error_with_not_enough_data_exception(
    fresh_db,
    tmp_path,
):
    data_source = DataSource(name="short-history-source", type="test")
    asset_type = GenericAssetType(name="short-history-asset-type")
    asset = Asset(
        name="Short history test asset",
        generic_asset_type=asset_type,
        latitude=1.0,
        longitude=1.0,
    )
    sensor = Sensor(
        name="short-history-target",
        generic_asset=asset,
        unit="kW",
        event_resolution=timedelta(minutes=15),
    )
    fresh_db.session.add_all([data_source, asset_type, asset, sensor])
    fresh_db.session.flush()

    history_index = pd.date_range(
        datetime(2025, 1, 1),
        datetime(2025, 1, 3, 23, 45),
        freq="15min",
        tz="UTC",
    )
    beliefs = [
        TimedBelief(
            sensor=sensor,
            event_start=event_start,
            event_value=float(i % 10),
            source=data_source,
            belief_horizon=timedelta(0),
        )
        for i, event_start in enumerate(history_index)
    ]
    fresh_db.session.add_all(beliefs)
    fresh_db.session.commit()

    pipeline = TrainPredictPipeline(
        config={"train-start": "2025-01-01T00:00+00:00"},
    )

    with pytest.raises(NotEnoughDataException) as excinfo:
        pipeline.compute(
            parameters={
                "sensor": sensor.id,
                "model-save-dir": str(tmp_path / "models"),
                "output-path": None,
                "start": "2025-01-04T00:00+00:00",
                "end": "2025-01-08T00:00+00:00",
                "sensor-to-save": None,
                "max-forecast-horizon": "PT96H",
                "forecast-frequency": "PT1H",
                "probabilistic": False,
            }
        )

    assert "Not enough training data for the requested forecast horizon" in str(
        excinfo.value
    )


# Test that a config carrying both training limits trains on the shorter of the two
@pytest.mark.parametrize(
    ["config", "params"],
    [
        (
            {
                # "model": "CustomLGBM",
                "retrain-frequency": "P1D",
                "train-start": "2025-01-01T00:00+02:00",
                "max-training-period": "P10D",  # cap at 10 days
            },
            {
                "sensor": "solar-sensor",
                "output-path": None,
                "end": "2025-01-30T00:00+02:00",
                "sensor-to-save": None,
                "start": "2025-01-29T00:00+02:00",
                "max-forecast-horizon": "PT1H",
                "forecast-frequency": "PT1H",
                "probabilistic": False,
            },
        ),
    ],
)
def test_train_period_takes_the_shorter_of_two_limits(
    setup_fresh_test_forecast_data,
    config,  # config passed to the Forecaster
    params,  # parameters passed to the compute method of the Forecaster
    caplog,
):
    """A config naming both training limits trains on whichever asks for less data.

    The deprecated max-training-period says the same thing as train-period,
    so carrying both is asking twice, and the shorter of the two is all either allows.
    """
    sensor = setup_fresh_test_forecast_data[params["sensor"]]
    params["sensor"] = sensor.id

    with caplog.at_level(logging.WARNING):
        pipeline = TrainPredictPipeline(config=config)
        pipeline.compute(parameters=params)

    config_used = pipeline._config
    assert config_used["missing_threshold"] == 1
    assert config_used["train_period_in_hours"] == timedelta(days=10) / timedelta(
        hours=1
    ), "the shorter of the two limits should decide"


def test_train_predict_pipeline_trains_on_the_sources_the_target_names(
    app,
    setup_fresh_test_forecast_data,
    fresh_db,
):
    """The source filters on a target decide what the model learns, while the forecast is recorded on the sensor itself.

    The target sensor holds two stories about the same events: the readings the fixture recorded,
    and a second source reporting a flat, far higher value.
    Which of the two a forecast reflects should follow the sources the target names.
    """
    target_sensor = setup_fresh_test_forecast_data["solar-sensor"]
    trusted_source = fresh_db.session.execute(
        select(DataSource).filter_by(name="Seita", type="demo script")
    ).scalar_one()
    noisy_source = DataSource(name="noisy-target-source", type="demo script")
    noisy_value = 100000.0
    fresh_db.session.add(noisy_source)
    fresh_db.session.add_all(
        [
            TimedBelief(
                sensor=target_sensor,
                event_start=as_server_time(event_start),
                event_value=noisy_value,
                belief_horizon=timedelta(hours=0),
                source=noisy_source,
            )
            for event_start in pd.date_range(
                datetime(2025, 1, 1), datetime(2025, 1, 7, 23), freq="60min"
            )
        ]
    )
    fresh_db.session.commit()

    base_params = {
        "output-path": None,
        "start": "2025-01-08T00:00+00:00",
        "end": "2025-01-08T02:00+00:00",
        "max-forecast-horizon": "PT1H",
        "forecast-frequency": "PT1H",
        "dry-run": True,
    }

    def forecast_naming(source) -> list[dict]:
        pipeline = TrainPredictPipeline(
            config={"train-start": "2025-01-01T00:00+00:00"}
        )
        return pipeline.compute(
            parameters={
                **base_params,
                "sensor": {"sensor": target_sensor.id, "sources": [source.id]},
            }
        )

    trusted_returns = forecast_naming(trusted_source)
    noisy_returns = forecast_naming(noisy_source)

    assert float(trusted_returns[0]["data"]["event_value"].mean()) < noisy_value / 2
    assert float(noisy_returns[0]["data"]["event_value"].mean()) > noisy_value / 2
    # Forecasts are recorded on the sensor itself, not on a source-filtered view of it.
    assert trusted_returns[0]["sensor"] == target_sensor
    assert trusted_returns[0]["data"].sensor == target_sensor


def test_probabilistic_forecasts_hold_ordered_quantiles(
    app,
    setup_fresh_test_forecast_data,
):
    """A probabilistic forecast gives each event its 10%, 50% and 90% quantiles, in that order of value."""
    sensor = setup_fresh_test_forecast_data["solar-sensor"]
    pipeline = TrainPredictPipeline(config={"train-start": "2025-01-01T00:00+02:00"})
    returns = pipeline.compute(
        parameters={
            "sensor": sensor.id,
            "start": "2025-01-07T00:00+02:00",
            "end": "2025-01-07T12:00+02:00",
            "max-forecast-horizon": "PT6H",
            "forecast-frequency": "PT6H",
            "probabilistic": True,
            "dry-run": True,
        }
    )
    df = returns[0]["data"].reset_index()

    # 2 viewpoints, 6 hourly events each, 3 quantiles per event.
    assert len(df) == 2 * 6 * 3
    assert sorted(df["cumulative_probability"].unique()) == [0.1, 0.5, 0.9]
    for _, beliefs in df.groupby(["event_start", "belief_time"]):
        beliefs = beliefs.sort_values("cumulative_probability")
        assert list(beliefs["cumulative_probability"]) == [0.1, 0.5, 0.9]
        assert beliefs["event_value"].is_monotonic_increasing


def test_prior_restricts_training_beliefs(
    app,
    setup_fresh_test_forecast_data_with_anomalous_beliefs,
):
    """
    Verify that the 'prior' parameter restricts which beliefs are used by the forecasting pipeline.

    The fixture provides a sensor with two sets of beliefs for Jan 1–7 2025:
    - Phase 1 (normal): value = 50 kW, recorded on Dec 31, 2024
    - Phase 2 (anomalous): value = 5000 kW, recorded on Jan 10, 2025

    When 'prior' is set before Jan 10, only Phase 1 beliefs are available,
    so the model is trained on normal values and produces low forecasts.
    When 'prior' is set after Jan 10, Phase 2 beliefs become the most recent
    per event, so the model is trained on anomalous values and produces high forecasts.
    """
    sensor = setup_fresh_test_forecast_data_with_anomalous_beliefs["anomaly-sensor"]

    normal_value = 50.0
    anomalous_value = 5000.0

    base_config = {
        "train-start": "2025-01-01T00:00+00:00",
    }
    base_params = {
        "sensor": sensor.id,
        "output-path": None,
        "start": "2025-01-08T00:00+00:00",
        "end": "2025-01-09T00:00+00:00",
        "sensor-to-save": None,
        "max-forecast-horizon": "PT1H",
        "forecast-frequency": "PT1H",
        "probabilistic": False,
    }

    # Run with prior before the anomalous beliefs (Jan 10) → only normal values used
    params_before_anomaly = {
        **base_params,
        "prior": "2025-01-05T00:00+00:00",  # before late_belief_time (Jan 10)
    }
    pipeline_before = TrainPredictPipeline(config=base_config)
    returns_before = pipeline_before.compute(parameters=params_before_anomaly)
    forecasts_before = returns_before[0]["data"]

    # Run with prior after the anomalous beliefs (Jan 10) → anomalous values used
    params_after_anomaly = {
        **base_params,
        "prior": "2025-01-15T00:00+00:00",  # after late_belief_time (Jan 10)
    }
    pipeline_after = TrainPredictPipeline(config=base_config)
    returns_after = pipeline_after.compute(parameters=params_after_anomaly)
    forecasts_after = returns_after[0]["data"]

    mean_before = float(forecasts_before["event_value"].mean())
    mean_after = float(forecasts_after["event_value"].mean())

    # When prior is before the anomaly, forecasts should reflect normal values (close to 50)
    assert mean_before < anomalous_value / 2, (
        f"Forecasts with prior before anomaly should be well below {anomalous_value / 2}, "
        f"but mean was {mean_before:.1f}"
    )

    # When prior is after the anomaly, forecasts should reflect anomalous values (close to 5000)
    assert mean_after > normal_value * 5, (
        f"Forecasts with prior after anomaly should be well above {normal_value * 5}, "
        f"but mean was {mean_after:.1f}"
    )

    # The two runs must produce meaningfully different forecasts
    assert mean_after > mean_before * 10, (
        f"Forecasts after anomaly ({mean_after:.1f}) should be at least 10x higher "
        f"than forecasts before anomaly ({mean_before:.1f})"
    )


def test_future_regressor_split_selects_latest_known_value_per_regressor(monkeypatch):
    target_sensor = type(
        "SensorStub",
        (),
        {"name": "target", "id": 1, "event_resolution": timedelta(hours=1)},
    )()
    future_regressor_a = type(
        "SensorStub",
        (),
        {"name": "weather-a", "id": 2, "event_resolution": timedelta(hours=1)},
    )()
    future_regressor_b = type(
        "SensorStub",
        (),
        {"name": "weather-b", "id": 3, "event_resolution": timedelta(hours=1)},
    )()

    pipeline = BasePipeline(
        target_sensor=target_sensor,
        future_regressors=[future_regressor_a, future_regressor_b],
        past_regressors=[],
        n_steps_to_predict=1,
        max_forecast_horizon=1,
        forecast_frequency=1,
        event_starts_after=datetime(2025, 1, 8, 9),
        event_ends_before=datetime(2025, 1, 8, 10),
    )
    forecast_belief_time = pd.Timestamp("2025-01-08T10:00:00")
    regressor_a, regressor_b = pipeline.future_regressors

    df = pd.DataFrame(
        [
            {
                "event_start": pd.Timestamp("2025-01-08T09:00:00"),
                "belief_time": forecast_belief_time - pd.Timedelta(minutes=30),
                pipeline.target: None,
                regressor_a: 3.0,
                regressor_b: None,
            },
            {
                "event_start": pd.Timestamp("2025-01-08T09:00:00"),
                "belief_time": forecast_belief_time,
                pipeline.target: 1.0,
                regressor_a: 4.0,
                regressor_b: None,
            },
            {
                "event_start": pd.Timestamp("2025-01-08T10:00:00"),
                "belief_time": forecast_belief_time - pd.Timedelta(minutes=30),
                pipeline.target: None,
                regressor_a: 5.0,
                regressor_b: None,
            },
            {
                "event_start": pd.Timestamp("2025-01-08T10:00:00"),
                "belief_time": forecast_belief_time - pd.Timedelta(minutes=15),
                pipeline.target: None,
                regressor_a: None,
                regressor_b: 7.0,
            },
            {
                "event_start": pd.Timestamp("2025-01-08T10:00:00"),
                "belief_time": forecast_belief_time - pd.Timedelta(minutes=10),
                pipeline.target: None,
                regressor_a: None,
                regressor_b: 8.0,
            },
            {
                "event_start": pd.Timestamp("2025-01-08T10:00:00"),
                "belief_time": forecast_belief_time + pd.Timedelta(minutes=5),
                pipeline.target: None,
                regressor_a: 50.0,
                regressor_b: 80.0,
            },
        ]
    )

    captured_future_frames = []

    # Capture the covariate frame before missing-value filling converts it
    # to a Darts TimeSeries. This keeps the test focused on in-memory belief
    # selection instead of requiring database-backed sensor data.
    def capture_frame(self, df, sensors, sensor_names, start, end, **kwargs):
        if sensor_names == self.future_regressors:
            captured_future_frames.append(df.copy())
        return df

    monkeypatch.setattr(BasePipeline, "detect_and_fill_missing_values", capture_frame)

    pipeline.split_data_all_beliefs(df)

    assert len(captured_future_frames) == 1, (
        "Expected one future-covariate frame because this one-step pipeline "
        "prepares exactly one split."
    )
    selected = captured_future_frames[0].set_index("event_start")
    assert selected.loc[pd.Timestamp("2025-01-08T09:00:00"), regressor_a] == 4.0, (
        "Expected regressor A's latest known realized value for the historical "
        "event, because it has the latest non-null belief by forecast time."
    )
    assert selected.loc[pd.Timestamp("2025-01-08T10:00:00"), regressor_a] == 5.0, (
        "Expected regressor A's available forecast value to survive even though "
        "regressor B has a later belief on a different joined row."
    )
    assert selected.loc[pd.Timestamp("2025-01-08T10:00:00"), regressor_b] == 8.0, (
        "Expected regressor B's latest known forecast value, because selection "
        "happens independently per regressor."
    )
    assert 50.0 not in set(selected[regressor_a].dropna()), (
        "Expected regressor A's future belief recorded after the forecast "
        "belief_time to be excluded."
    )
    assert 80.0 not in set(selected[regressor_b].dropna()), (
        "Expected regressor B's future belief recorded after the forecast "
        "belief_time to be excluded."
    )


def test_past_regressor_split_selects_latest_known_value_per_regressor(monkeypatch):
    # The meters record 15-minute events, so their beliefs about the 09:00 event, recorded at 09:30 and 09:45, are realized.
    target_sensor = type(
        "SensorStub",
        (),
        {"name": "target", "id": 1, "event_resolution": timedelta(hours=1)},
    )()
    past_regressor_a = type(
        "SensorStub",
        (),
        {"name": "meter-a", "id": 2, "event_resolution": timedelta(minutes=15)},
    )()
    past_regressor_b = type(
        "SensorStub",
        (),
        {"name": "meter-b", "id": 3, "event_resolution": timedelta(minutes=15)},
    )()

    pipeline = BasePipeline(
        target_sensor=target_sensor,
        future_regressors=[],
        past_regressors=[past_regressor_a, past_regressor_b],
        n_steps_to_predict=1,
        max_forecast_horizon=1,
        forecast_frequency=1,
        event_starts_after=datetime(2025, 1, 8, 9),
        event_ends_before=datetime(2025, 1, 8, 10),
    )
    forecast_belief_time = pd.Timestamp("2025-01-08T10:00:00")
    regressor_a, regressor_b = pipeline.past_regressors

    df = pd.DataFrame(
        [
            {
                "event_start": pd.Timestamp("2025-01-08T09:00:00"),
                "belief_time": forecast_belief_time - pd.Timedelta(minutes=30),
                pipeline.target: None,
                regressor_a: 5.0,
                regressor_b: None,
            },
            {
                "event_start": pd.Timestamp("2025-01-08T09:00:00"),
                "belief_time": forecast_belief_time - pd.Timedelta(minutes=15),
                pipeline.target: None,
                regressor_a: None,
                regressor_b: 7.0,
            },
            {
                "event_start": pd.Timestamp("2025-01-08T09:00:00"),
                "belief_time": forecast_belief_time,
                pipeline.target: 1.0,
                regressor_a: None,
                regressor_b: None,
            },
        ]
    )

    captured_past_frames = []

    # Capture the covariate frame before missing-value filling converts it
    # to a Darts TimeSeries. This keeps the test focused on in-memory belief
    # selection instead of requiring database-backed sensor data.
    def capture_frame(self, df, sensors, sensor_names, start, end, **kwargs):
        if sensor_names == self.past_regressors:
            captured_past_frames.append(df.copy())
        return df

    monkeypatch.setattr(BasePipeline, "detect_and_fill_missing_values", capture_frame)

    pipeline.split_data_all_beliefs(df)

    assert len(captured_past_frames) == 1, (
        "Expected one past-covariate frame because this one-step pipeline "
        "prepares exactly one split."
    )
    selected = captured_past_frames[0].set_index("event_start")
    assert selected.loc[pd.Timestamp("2025-01-08T09:00:00"), regressor_a] == 5.0, (
        "Expected past regressor A's value to survive even though past "
        "regressor B is known on a different joined row."
    )
    assert selected.loc[pd.Timestamp("2025-01-08T09:00:00"), regressor_b] == 7.0, (
        "Expected past regressor B's value to survive because selection happens "
        "independently per regressor."
    )


def test_past_regressor_known_until_before_the_predictions_is_delayed_not_held_flat(
    monkeypatch,
):
    """A past regressor whose last known value ends 3 hours before the predictions start is shifted 3 hours later, rather than held flat over those hours (#3013).

    For example, load published with a delay, in a price forecast made the day before the day it forecasts.
    A regressor known up to the predictions' start keeps its timing.
    """
    target_sensor = type(
        "SensorStub",
        (),
        {"name": "target", "id": 1, "event_resolution": timedelta(hours=1)},
    )()
    load = type(
        "SensorStub",
        (),
        {"name": "load", "id": 2, "event_resolution": timedelta(hours=1)},
    )()
    meter = type(
        "SensorStub",
        (),
        {"name": "meter", "id": 3, "event_resolution": timedelta(hours=1)},
    )()

    pipeline = BasePipeline(
        target_sensor=target_sensor,
        future_regressors=[],
        past_regressors=[load, meter],
        n_steps_to_predict=1,
        max_forecast_horizon=1,
        forecast_frequency=1,
        event_starts_after=datetime(2025, 1, 8, 0),
        event_ends_before=datetime(2025, 1, 8, 10),
    )
    load_column, meter_column = pipeline.past_regressors
    hours = pd.date_range("2025-01-08T00:00:00", "2025-01-08T09:00:00", freq="h")
    belief_time = pd.Timestamp("2025-01-08T10:00:00")
    df = pd.DataFrame(
        {
            "event_start": hours,
            "belief_time": belief_time,
            pipeline.target: np.arange(10.0),
            # Load is known up to the 06:00 event, so 3 hours before the predictions start at 10:00.
            load_column: [100.0 + h for h in range(7)] + [np.nan] * 3,
            meter_column: [200.0 + h for h in range(10)],
        }
    )

    captured_past_frames = []

    def capture_frame(self, df, sensors, sensor_names, start, end, **kwargs):
        if sensor_names == self.past_regressors:
            captured_past_frames.append(df.copy())
        return df

    monkeypatch.setattr(BasePipeline, "detect_and_fill_missing_values", capture_frame)

    pipeline.split_data_all_beliefs(df)

    (past,) = captured_past_frames
    past = past.set_index("event_start")
    # The latest known load (106 at 06:00) sits right before the predictions, and the hours before it keep their own values.
    assert past.loc[pd.Timestamp("2025-01-08T09:00:00"), load_column] == 106.0
    assert past.loc[pd.Timestamp("2025-01-08T08:00:00"), load_column] == 105.0
    assert past.loc[pd.Timestamp("2025-01-08T03:00:00"), load_column] == 100.0
    # No hour carries a made-up copy of the last known load.
    assert (past[load_column] == 106.0).sum() == 1
    # The meter, known up to the predictions, is not shifted.
    assert past.loc[pd.Timestamp("2025-01-08T09:00:00"), meter_column] == 209.0
    assert past.loc[pd.Timestamp("2025-01-08T00:00:00"), meter_column] == 200.0


@pytest.mark.parametrize(
    "resolution", [NominalDuration(days=1), timedelta(days=1)], ids=["P1D", "PT24H"]
)
def test_daily_past_regressor_is_delayed_by_whole_target_steps(resolution):
    """A daily past regressor known up to 10 hours before the predictions start is shifted 10 hours later, also if it records per calendar day.

    Its last reading then holds for the 24 hours right before the predictions.
    """
    target_sensor, daily_sensor = (
        type(
            "SensorStub",
            (),
            {
                "name": name,
                "id": sensor_id,
                "event_resolution": event_resolution,
                "get_attribute": lambda self, attribute, default=None: default,
            },
        )()
        for name, sensor_id, event_resolution in (
            ("target", 1, timedelta(hours=1)),
            ("daily", 2, resolution),
        )
    )
    pipeline = BasePipeline(
        target_sensor=target_sensor,
        future_regressors=[],
        past_regressors=[daily_sensor],
        n_steps_to_predict=1,
        max_forecast_horizon=1,
        forecast_frequency=1,
        event_starts_after=datetime(2025, 1, 6, 0),
        event_ends_before=datetime(2025, 1, 9, 10),
    )
    (daily_column,) = pipeline.past_regressors
    hours = pd.date_range("2025-01-06T00:00:00", "2025-01-09T09:00:00", freq="h")
    # The last known reading is that of 8 January, which ends 10 hours before the predictions start.
    readings = {pd.Timestamp(2025, 1, day): 100.0 * day for day in (6, 7, 8)}
    df = pd.DataFrame(
        {
            "event_start": hours,
            "belief_time": pd.Timestamp("2025-01-09T10:00:00"),
            pipeline.target: np.arange(float(len(hours))),
            daily_column: [readings.get(hour, np.nan) for hour in hours],
        }
    )

    past_covariates, *_ = pipeline.split_data_all_beliefs(df)

    past = past_covariates[0].to_series()
    assert (past["2025-01-08T10:00":"2025-01-09T09:00"] == 800.0).all()
    assert (past["2025-01-07T10:00":"2025-01-08T09:00"] == 700.0).all()


def test_a_target_known_until_before_the_predictions_is_forecast_from_its_last_known_value(
    app, fresh_db, setup_fresh_test_forecast_data, monkeypatch
):
    """A target known until a day before the predictions start is not filled flat over that day, but forecast from its last known value (#3013).

    For example, day-ahead prices forecast before their auction for the day after tomorrow.
    The forecasts still cover exactly the requested window.
    """
    target = setup_fresh_test_forecast_data["solar-sensor"]
    last_known = pd.Timestamp(
        fresh_db.session.scalar(
            select(func.max(TimedBelief.event_start)).filter_by(sensor_id=target.id)
        )
    )

    target_ends = []
    detect_and_fill_missing_values = BasePipeline.detect_and_fill_missing_values

    def record_target_end(self, df, sensors, sensor_names, start, end, **kwargs):
        if sensor_names == [self.target]:
            target_ends.append(pd.Timestamp(end, tz="UTC"))
        return detect_and_fill_missing_values(
            self, df, sensors, sensor_names, start, end, **kwargs
        )

    monkeypatch.setattr(
        BasePipeline, "detect_and_fill_missing_values", record_target_end
    )

    returns = TrainPredictPipeline(
        config={"train-start": "2025-01-01T00:00+01:00"}
    ).compute(
        parameters={
            "sensor": target.id,
            "output-path": None,
            # The target is known up to the end of 7 January, a day before the predictions start
            "start": "2025-01-09T00:00+01:00",
            "end": "2025-01-10T00:00+01:00",
            "max-forecast-horizon": "PT24H",
            "forecast-frequency": "PT24H",
            "probabilistic": False,
        }
    )

    # Neither training nor prediction reads the target past its last known value.
    assert target_ends
    assert max(target_ends) <= last_known, (
        "Expected the target's series to end at its last known value, "
        "rather than run on to the predictions' start over a made-up day."
    )
    # The forecasts cover the requested day, and nothing of the day before it.
    event_starts = pd.DatetimeIndex(
        returns[0]["data"].index.get_level_values("event_start")
    )
    assert event_starts.min() == pd.Timestamp("2025-01-09T00:00+01:00")
    assert event_starts.max() == pd.Timestamp("2025-01-09T23:00+01:00")
    assert len(event_starts.unique()) == 24


def test_a_target_that_lags_behind_still_reads_the_latest_regressor_forecast(
    app, fresh_db, setup_fresh_test_forecast_data, monkeypatch
):
    """A meter that reports hours late does not keep the model from reading a weather forecast recorded in those hours.

    The forecast starts from the meter's last known value, but is made at the requested start, with what is known then.
    """
    target = setup_fresh_test_forecast_data["solar-sensor"]
    weather = setup_fresh_test_forecast_data["irradiance-sensor"]
    # The target is known up to 8 January, 00:00, which is 8 hours before the predictions start.
    start = pd.Timestamp("2025-01-08T08:00+00:00")
    source = fresh_db.session.scalar(select(DataSource).filter_by(name="Seita"))
    for recorded_at, value in (
        (pd.Timestamp("2025-01-07T18:00+00:00"), 100.0),
        (pd.Timestamp("2025-01-08T06:00+00:00"), 200.0),
        (pd.Timestamp("2025-01-08T09:00+00:00"), 300.0),  # after the start
    ):
        fresh_db.session.add_all(
            TimedBelief(
                sensor=weather,
                source=source,
                event_start=start + pd.Timedelta(hours=h),
                belief_time=recorded_at,
                event_value=value,
            )
            for h in range(2, 6)
        )
    fresh_db.session.flush()

    read = []
    predict = CustomLGBM.predict

    def record_regressors(self, series, past_covariates, future_covariates, **kwargs):
        read.append(future_covariates.to_series())
        return predict(self, series, past_covariates, future_covariates, **kwargs)

    monkeypatch.setattr(CustomLGBM, "predict", record_regressors)
    TrainPredictPipeline(
        config={
            "train-start": "2025-01-01T00:00+00:00",
            "future-regressors": [weather.id],
        }
    ).compute(
        parameters={
            "sensor": target.id,
            "output-path": None,
            "start": start.isoformat(),
            "duration": "PT12H",
            "probabilistic": False,
        }
    )

    (regressor,) = read
    assert regressor[pd.Timestamp("2025-01-08T10:00")] == 200.0, (
        "Expected the latest weather forecast known at the requested start, "
        "rather than the latest one known when the target's history ends."
    )


def test_future_regressor_splits_use_only_beliefs_known_at_forecast_belief_time(
    monkeypatch,
):
    target_sensor = type(
        "SensorStub",
        (),
        {"name": "target", "id": 1, "event_resolution": timedelta(hours=1)},
    )()
    future_regressor = type(
        "SensorStub",
        (),
        {"name": "weather", "id": 2, "event_resolution": timedelta(hours=1)},
    )()

    pipeline = BasePipeline(
        target_sensor=target_sensor,
        future_regressors=[future_regressor],
        past_regressors=[],
        n_steps_to_predict=1,
        max_forecast_horizon=1,
        forecast_frequency=1,
        event_starts_after=datetime(2025, 1, 7, 23),
        event_ends_before=datetime(2025, 1, 8, 1),
        predict_start=datetime(2025, 1, 8),
        predict_end=datetime(2025, 1, 8, 1),
    )
    forecast_belief_time = pd.Timestamp("2025-01-08T00:00:00")
    future_col = pipeline.future_regressors[0]

    df = pd.DataFrame(
        [
            # Historical forecast belief: known at forecast belief time, but not realized,
            # so it should not be used for the past part of the regressor split.
            {
                "event_start": pd.Timestamp("2025-01-07T23:00:00"),
                "belief_time": forecast_belief_time - pd.Timedelta(hours=2),
                pipeline.target: None,
                future_col: 88.0,
            },
            # Historical realized belief: known exactly at forecast belief time,
            # so this is the admissible value for the past event.
            {
                "event_start": pd.Timestamp("2025-01-07T23:00:00"),
                "belief_time": forecast_belief_time,
                pipeline.target: 1.0,
                future_col: 10.0,
            },
            # Historical realized belief: recorded after forecast belief time,
            # so it must be rejected even though it is the latest realized value.
            {
                "event_start": pd.Timestamp("2025-01-07T23:00:00"),
                "belief_time": forecast_belief_time + pd.Timedelta(minutes=30),
                pipeline.target: 1.0,
                future_col: 99.0,
            },
            # Future forecast belief: known at forecast belief time and still a forecast,
            # so this is admissible for the future part of the split.
            {
                "event_start": pd.Timestamp("2025-01-08T00:00:00"),
                "belief_time": forecast_belief_time - pd.Timedelta(minutes=5),
                pipeline.target: None,
                future_col: 20.0,
            },
            # Future forecast belief: not known at forecast belief time,
            # so it must be excluded even though it is for the same event.
            {
                "event_start": pd.Timestamp("2025-01-08T00:00:00"),
                "belief_time": forecast_belief_time + pd.Timedelta(minutes=5),
                pipeline.target: None,
                future_col: 77.0,
            },
            # Future forecast belief exactly known at forecast belief time,
            # proving the forecast belief-time boundary itself remains admissible.
            {
                "event_start": pd.Timestamp("2025-01-08T01:00:00"),
                "belief_time": forecast_belief_time,
                pipeline.target: None,
                future_col: 30.0,
            },
        ]
    )

    captured_future_frames = []

    # Capture the future-regressor frame after split_data_all_beliefs has applied
    # belief-time filtering, but before missing-value filling can alter its shape.
    # This lets the assertions below inspect which beliefs survived the split.
    def capture_frame(self, df, sensors, sensor_names, start, end, **kwargs):
        if sensor_names == self.future_regressors:
            captured_future_frames.append(df.copy())
        return df

    monkeypatch.setattr(BasePipeline, "detect_and_fill_missing_values", capture_frame)

    pipeline.split_data_all_beliefs(df, is_predict_pipeline=True)

    assert len(captured_future_frames) == 1
    values_by_event = captured_future_frames[0].set_index("event_start")[future_col]
    assert values_by_event.loc[pd.Timestamp("2025-01-07T23:00:00")] == 10.0
    assert values_by_event.loc[pd.Timestamp("2025-01-08T00:00:00")] == 20.0
    assert values_by_event.loc[pd.Timestamp("2025-01-08T01:00:00")] == 30.0
    assert 88.0 not in set(values_by_event)
    assert 99.0 not in set(values_by_event)
    assert 77.0 not in set(values_by_event)


def test_forecast_only_future_regressor_populates_training_window(monkeypatch):
    """A future regressor may only ever record ex-ante beliefs (e.g. day-ahead market fundamentals, whose belief time never passes the event start).

    The training window must then fall back to the latest forecasts instead of coming out empty,
    while realized values still win where they exist.
    """
    target_sensor = type(
        "SensorStub",
        (),
        {"name": "target", "id": 1, "event_resolution": timedelta(hours=1)},
    )()
    forecast_only_regressor = type(
        "SensorStub",
        (),
        {"name": "residual-load", "id": 2, "event_resolution": timedelta(hours=1)},
    )()
    revised_regressor = type(
        "SensorStub",
        (),
        {"name": "weather", "id": 3, "event_resolution": timedelta(hours=1)},
    )()

    pipeline = BasePipeline(
        target_sensor=target_sensor,
        future_regressors=[forecast_only_regressor, revised_regressor],
        past_regressors=[],
        n_steps_to_predict=1,
        max_forecast_horizon=1,
        forecast_frequency=1,
        event_starts_after=datetime(2025, 1, 8, 6),
        event_ends_before=datetime(2025, 1, 8, 10),
    )
    regressor_a, regressor_b = pipeline.future_regressors

    day_ahead = pd.Timedelta(hours=21)
    rows = []
    for hour, value_a, value_b in [
        (6, 1.0, 10.0),
        (7, 2.0, 20.0),
        (8, 3.0, 30.0),
        (9, 4.0, 40.0),
        (10, 5.0, 50.0),
        (11, 6.0, 60.0),
    ]:
        event_start = pd.Timestamp(f"2025-01-08T{hour:02d}:00:00")
        # Day-ahead beliefs only: each belief precedes its event start.
        rows.append(
            {
                "event_start": event_start,
                "belief_time": event_start - day_ahead,
                pipeline.target: None,
                regressor_a: value_a,
                regressor_b: value_b,
            }
        )
        if hour <= 9:
            # The target realizes ex post, but neither regressor does here,
            # so these rows must not shadow the day-ahead regressor beliefs.
            rows.append(
                {
                    "event_start": event_start,
                    "belief_time": event_start + pd.Timedelta(minutes=30),
                    pipeline.target: 100.0 + hour,
                    regressor_a: None,
                    regressor_b: None,
                }
            )
    # Regressor B alone gets one realized revision within the training window.
    rows.append(
        {
            "event_start": pd.Timestamp("2025-01-08T07:00:00"),
            "belief_time": pd.Timestamp("2025-01-08T08:00:00"),
            pipeline.target: None,
            regressor_a: None,
            regressor_b: 25.0,
        }
    )
    df = pd.DataFrame(rows)

    captured_future_frames = []

    # Capture the covariate frame before missing-value filling converts it to a Darts TimeSeries.
    # This keeps the test focused on in-memory belief selection,
    # instead of requiring database-backed sensor data.
    def capture_frame(self, df, sensors, sensor_names, start, end, **kwargs):
        if sensor_names == self.future_regressors:
            captured_future_frames.append(df.copy())
        return df

    monkeypatch.setattr(BasePipeline, "detect_and_fill_missing_values", capture_frame)

    pipeline.split_data_all_beliefs(df)

    assert len(captured_future_frames) == 1, (
        "Expected one future-covariate frame because this one-step pipeline "
        "prepares exactly one split."
    )
    selected = captured_future_frames[0].set_index("event_start")
    for hour, expected in [(6, 1.0), (7, 2.0), (8, 3.0), (9, 4.0)]:
        assert (
            selected.loc[pd.Timestamp(f"2025-01-08T{hour:02d}:00:00"), regressor_a]
            == expected
        ), (
            "Expected the forecast-only regressor's day-ahead values to fill "
            "the training window, because no realized beliefs exist to prefer."
        )
    assert selected.loc[pd.Timestamp("2025-01-08T10:00:00"), regressor_a] == 5.0
    assert selected.loc[pd.Timestamp("2025-01-08T11:00:00"), regressor_a] == 6.0
    assert selected.loc[pd.Timestamp("2025-01-08T07:00:00"), regressor_b] == 25.0, (
        "Expected the realized revision to win over the day-ahead belief for "
        "the same event, because its belief time is necessarily later."
    )
    assert selected.loc[pd.Timestamp("2025-01-08T06:00:00"), regressor_b] == 10.0, (
        "Expected the day-ahead fall-back to apply per event, so a realized "
        "revision for one event does not affect its neighbours."
    )


def test_future_regressor_beliefs_after_gate_closure_are_realized_without_fall_back(
    app, fresh_db, setup_fresh_test_forecast_data, monkeypatch
):
    """Day-ahead beliefs recorded at or after gate closure count as realized, as the sensor's knowledge horizon defines it.

    So with a gate-closure knowledge horizon, such a sensor's values reach the training window as realized values,
    and need no fall-back to forecasts;
    a belief recorded before gate closure stays a forecast, and gives way to the realized one.
    """
    solar = setup_fresh_test_forecast_data["solar-sensor-1"]
    prices = Sensor(
        name="day-ahead prices",
        generic_asset=solar.generic_asset,
        unit="EUR/MWh",
        event_resolution=timedelta(hours=1),
        # Gate closure: noon the day before, in the market's timezone
        knowledge_horizon=(
            x_days_ago_at_y_oclock,
            {"x": 1, "y": 12, "z": "Europe/Amsterdam"},
        ),
    )
    fresh_db.session.add(prices)
    expected_values = {}
    recorded_before_gate_closure = set()
    for belief in fresh_db.session.scalars(
        select(TimedBelief).filter_by(sensor_id=solar.id)
    ).all():
        event_start = pd.Timestamp(belief.event_start)
        gate_closure = event_start.tz_convert(
            "Europe/Amsterdam"
        ).normalize() - pd.Timedelta(hours=12)
        if event_start < pd.Timestamp("2025-01-06T00:00+00:00"):
            # Published an hour after gate closure
            belief_times = [gate_closure + pd.Timedelta(hours=1)]
        elif event_start < pd.Timestamp("2025-01-07T00:00+00:00"):
            # Recorded right at gate closure
            belief_times = [gate_closure]
        else:
            # Forecast an hour before gate closure, then published an hour after it
            belief_times = [
                gate_closure - pd.Timedelta(hours=1),
                gate_closure + pd.Timedelta(hours=1),
            ]
            recorded_before_gate_closure.add(belief_times[0].tz_convert("UTC"))
        for belief_time in belief_times:
            fresh_db.session.add(
                TimedBelief(
                    sensor=prices,
                    source=belief.source,
                    event_start=event_start,
                    belief_time=belief_time,
                    event_value=belief.event_value
                    + (1000 if belief_time < gate_closure else 0),
                )
            )
        expected_values[event_start.tz_convert("UTC")] = belief.event_value
    fresh_db.session.flush()

    loaded_frames = []
    load_data_all_beliefs = BasePipeline.load_data_all_beliefs

    def capture_loaded_frame(self):
        df = load_data_all_beliefs(self)
        # Skip the probe that only looks up how far the target reaches
        if self.future_regressors:
            loaded_frames.append((self.future_regressors[0], df.copy()))
        return df

    future_values = []
    fill_missing_values = BasePipeline._fill_missing_values

    def collect_values(self, data, sensor, sensor_name, *args, **kwargs):
        if sensor.id == prices.id:
            future_values.append(data.set_index("event_start")[sensor_name])
        return fill_missing_values(self, data, sensor, sensor_name, *args, **kwargs)

    monkeypatch.setattr(BasePipeline, "load_data_all_beliefs", capture_loaded_frame)
    monkeypatch.setattr(BasePipeline, "_fill_missing_values", collect_values)

    TrainPredictPipeline(
        config={
            "future-regressors": [prices.id],
            "train-start": "2025-01-01T00:00+02:00",
        }
    ).compute(
        parameters={
            "sensor": setup_fresh_test_forecast_data["solar-sensor"].id,
            "output-path": None,
            "start": "2025-01-08T00:00+02:00",
            "end": "2025-01-09T00:00+02:00",
            "max-forecast-horizon": "PT1H",
            "forecast-frequency": "PT24H",
            "probabilistic": False,
        }
    )

    # Realized means a belief horizon of zero or less: recorded at or after gate closure, not after the event
    assert loaded_frames
    name, loaded = loaded_frames[0]
    loaded = loaded.dropna(subset=[name])
    realized = loaded[_realized_column(name)].astype(bool)
    # The pipeline's frame holds UTC times without a timezone
    before_gate_closure = pd.to_datetime(loaded["belief_time"], utc=True).isin(
        recorded_before_gate_closure
    )
    assert before_gate_closure.any()
    assert realized[~before_gate_closure].all(), (
        "Expected every belief recorded at or after gate closure to count as realized, "
        "because the sensor's knowledge horizon puts its knowledge time at gate closure."
    )
    assert not realized[
        before_gate_closure
    ].any(), "Expected beliefs recorded before gate closure to stay forecasts."

    # Every event in the training window has a realized value, so the fall-back to forecasts never applies:
    # each event gets its realized value, also where a forecast was recorded before gate closure.
    assert future_values
    training_values = future_values[0].dropna()
    training_values.index = pd.to_datetime(training_values.index, utc=True)
    assert training_values.index.max() >= pd.Timestamp(
        "2025-01-07T12:00+00:00"
    ), "Expected the training window to reach the events with a forecast recorded before gate closure."
    for event_start, value in training_values.items():
        assert value == expected_values[event_start]


def test_annotation_regressor_split_preserves_annotation_columns(monkeypatch):
    target_sensor = type(
        "SensorStub",
        (),
        {"name": "target", "id": 1, "event_resolution": timedelta(hours=1)},
    )()

    pipeline = BasePipeline(
        target_sensor=target_sensor,
        future_regressors=[],
        past_regressors=[],
        n_steps_to_predict=1,
        max_forecast_horizon=1,
        forecast_frequency=1,
        event_starts_after=datetime(2025, 1, 7, 23),
        event_ends_before=datetime(2025, 1, 8, 1),
        predict_start=datetime(2025, 1, 8),
        predict_end=datetime(2025, 1, 8, 1),
        annotation_regressors=[
            {"asset": 1, "annotation_type": "label", "name": "shutdown"}
        ],
    )
    annotation_col = pipeline.annotation_regressor_names[0]
    forecast_belief_time = pd.Timestamp("2025-01-08T00:00:00")

    df = pd.DataFrame(
        [
            {
                "event_start": pd.Timestamp("2025-01-07T23:00:00"),
                "belief_time": forecast_belief_time,
                pipeline.target: 1.0,
                annotation_col: 0.0,
            },
            {
                "event_start": pd.Timestamp("2025-01-08T00:00:00"),
                "belief_time": forecast_belief_time,
                pipeline.target: None,
                annotation_col: 1.0,
            },
            {
                "event_start": pd.Timestamp("2025-01-08T01:00:00"),
                "belief_time": forecast_belief_time,
                pipeline.target: None,
                annotation_col: 1.0,
            },
        ]
    )

    captured_future_frames = []

    def capture_frame(self, df, sensors, sensor_names, start, end, **kwargs):
        if sensor_names == self.annotation_regressor_names:
            captured_future_frames.append(df.copy())
        return df

    monkeypatch.setattr(BasePipeline, "detect_and_fill_missing_values", capture_frame)

    pipeline.split_data_all_beliefs(df, is_predict_pipeline=True)

    assert len(captured_future_frames) == 1
    values_by_event = captured_future_frames[0].set_index("event_start")[annotation_col]
    assert values_by_event.loc[pd.Timestamp("2025-01-07T23:00:00")] == 0.0
    assert values_by_event.loc[pd.Timestamp("2025-01-08T00:00:00")] == 1.0
    assert values_by_event.loc[pd.Timestamp("2025-01-08T01:00:00")] == 1.0


def test_realized_future_regressors_use_latest_known_per_regressor_per_step(
    monkeypatch,
):
    # The weather regressors record 5-minute events, so all their beliefs about the 09:00 event, recorded from 09:10, are realized.
    target_sensor = type(
        "SensorStub",
        (),
        {"name": "target", "id": 1, "event_resolution": timedelta(hours=1)},
    )()
    future_regressor_a = type(
        "SensorStub",
        (),
        {"name": "weather-a", "id": 2, "event_resolution": timedelta(minutes=5)},
    )()
    future_regressor_b = type(
        "SensorStub",
        (),
        {"name": "weather-b", "id": 3, "event_resolution": timedelta(minutes=5)},
    )()

    pipeline = BasePipeline(
        target_sensor=target_sensor,
        future_regressors=[future_regressor_a, future_regressor_b],
        past_regressors=[],
        n_steps_to_predict=2,
        max_forecast_horizon=1,
        forecast_frequency=1,
        event_starts_after=datetime(2025, 1, 8, 9),
        event_ends_before=datetime(2025, 1, 8, 11),
        predict_start=datetime(2025, 1, 8, 10),
        predict_end=datetime(2025, 1, 8, 12),
    )
    regressor_a, regressor_b = pipeline.future_regressors

    df = pd.DataFrame(
        [
            {
                "event_start": pd.Timestamp("2025-01-08T09:00:00"),
                "belief_time": pd.Timestamp("2025-01-08T09:10:00"),
                pipeline.target: None,
                regressor_a: 1.0,
                regressor_b: None,
            },
            {
                "event_start": pd.Timestamp("2025-01-08T09:00:00"),
                "belief_time": pd.Timestamp("2025-01-08T09:40:00"),
                pipeline.target: None,
                regressor_a: None,
                regressor_b: 20.0,
            },
            {
                "event_start": pd.Timestamp("2025-01-08T09:00:00"),
                "belief_time": pd.Timestamp("2025-01-08T09:50:00"),
                pipeline.target: None,
                regressor_a: 2.0,
                regressor_b: None,
            },
            {
                "event_start": pd.Timestamp("2025-01-08T09:00:00"),
                "belief_time": pd.Timestamp("2025-01-08T10:00:00"),
                pipeline.target: 1.0,
                regressor_a: None,
                regressor_b: None,
            },
            {
                "event_start": pd.Timestamp("2025-01-08T09:00:00"),
                "belief_time": pd.Timestamp("2025-01-08T10:30:00"),
                pipeline.target: None,
                regressor_a: 3.0,
                regressor_b: None,
            },
            {
                "event_start": pd.Timestamp("2025-01-08T09:00:00"),
                "belief_time": pd.Timestamp("2025-01-08T10:45:00"),
                pipeline.target: None,
                regressor_a: None,
                regressor_b: 30.0,
            },
            {
                "event_start": pd.Timestamp("2025-01-08T10:00:00"),
                "belief_time": pd.Timestamp("2025-01-08T11:00:00"),
                pipeline.target: 2.0,
                regressor_a: None,
                regressor_b: None,
            },
        ]
    )

    captured_future_frames = []

    # Capture the covariate frame before missing-value filling converts it
    # to a Darts TimeSeries. This keeps the test focused on in-memory belief
    # selection instead of requiring database-backed sensor data.
    def capture_frame(self, df, sensors, sensor_names, start, end, **kwargs):
        if sensor_names == self.future_regressors:
            captured_future_frames.append(df.copy())
        return df

    monkeypatch.setattr(BasePipeline, "detect_and_fill_missing_values", capture_frame)

    pipeline.split_data_all_beliefs(df, is_predict_pipeline=True)

    assert len(captured_future_frames) == 2, (
        "Expected two future-covariate frames because the predict pipeline "
        "simulates two forecast belief_time steps."
    )
    first_step = captured_future_frames[0].set_index("event_start")
    second_step = captured_future_frames[1].set_index("event_start")
    event_start = pd.Timestamp("2025-01-08T09:00:00")

    assert first_step.loc[event_start, regressor_a] == 2.0, (
        "Expected the first forecast step to use regressor A's latest realized "
        "belief known by 10:00, not the older 09:10 belief."
    )
    assert first_step.loc[event_start, regressor_b] == 20.0, (
        "Expected the first forecast step to exclude regressor B's 10:45 belief "
        "because it is not known yet at 10:00."
    )
    assert second_step.loc[event_start, regressor_a] == 3.0, (
        "Expected the second forecast step to use regressor A's 10:30 belief "
        "because it is known by 11:00."
    )
    assert second_step.loc[event_start, regressor_b] == 30.0, (
        "Expected the second forecast step to use regressor B's 10:45 belief "
        "because it is known by 11:00."
    )


def test_future_regressor_changes_forecasts_in_forecast_belief_time_window(
    app, fresh_db, tmp_path
):
    """
    Integration check for deterministic regressor behavior around belief-time splitting.

    We build two target sensors with identical history, run one with a future regressor
    and one without, and assert the future-regressor run is more accurate. The
    target is constructed as a deterministic function of the weather regressor, so
    admitting the regressor forecasts known at each forecast belief time should
    improve the forecast.
    """
    db = fresh_db

    asset_type = GenericAssetType(name="deterministic-regressor-asset-type")
    asset = Asset(
        name="Deterministic regressor test asset",
        generic_asset_type=asset_type,
        latitude=1.0,
        longitude=1.0,
    )
    source_actual = DataSource(name="deterministic-regressor-actual", type="test")
    source_forecaster = DataSource(name="deterministic-regressor-forecast", type="test")
    db.session.add_all([asset_type, asset, source_actual, source_forecaster])
    db.session.flush()

    target_without_regressor = Sensor(
        name="target-without-regressor",
        generic_asset=asset,
        unit="kW",
        event_resolution=timedelta(hours=1),
    )
    target_with_regressor = Sensor(
        name="target-with-regressor",
        generic_asset=asset,
        unit="kW",
        event_resolution=timedelta(hours=1),
    )
    weather_regressor = Sensor(
        name="weather-regressor",
        generic_asset=asset,
        unit="kW",
        event_resolution=timedelta(hours=1),
    )
    db.session.add_all(
        [target_without_regressor, target_with_regressor, weather_regressor]
    )
    db.session.flush()

    history_index = pd.date_range(
        datetime(2025, 1, 1),
        datetime(2025, 1, 7, 23, 0),
        freq="1h",
        tz="UTC",
    )
    forecast_index = pd.date_range(
        datetime(2025, 1, 8),
        datetime(2025, 1, 8, 23, 0),
        freq="1h",
        tz="UTC",
    )

    # Deterministic but non-periodic-enough pattern so autoregressive-only models
    # cannot trivially extrapolate future behavior from target history alone.
    historical_regressor_values = [
        ((37 * i + 13) % 97) + ((i % 5) * 0.1) for i in range(len(history_index))
    ]
    future_regressor_values = [
        ((53 * i + 7) % 101) + 150 + ((i % 7) * 0.1) for i in range(len(forecast_index))
    ]
    target_historical_values = [3 * value + 5 for value in historical_regressor_values]
    target_future_truth = [3 * value + 5 for value in future_regressor_values]

    beliefs = []
    for ts, reg_value, target_value in zip(
        history_index,
        historical_regressor_values,
        target_historical_values,
    ):
        beliefs.extend(
            [
                TimedBelief(
                    sensor=weather_regressor,
                    event_start=ts,
                    event_value=reg_value,
                    source=source_actual,
                    belief_horizon=timedelta(0),
                ),
                TimedBelief(
                    sensor=target_with_regressor,
                    event_start=ts,
                    event_value=target_value,
                    source=source_actual,
                    belief_horizon=timedelta(0),
                ),
                TimedBelief(
                    sensor=target_without_regressor,
                    event_start=ts,
                    event_value=target_value,
                    source=source_actual,
                    belief_horizon=timedelta(0),
                ),
            ]
        )

    for ts, reg_value in zip(forecast_index, future_regressor_values):
        # Each weather-regressor forecast is issued five minutes before its
        # hourly event starts. That makes it a 65-minute-horizon forecast for
        # the full hourly event, while the pipeline issues target forecasts at
        # the start of each event with a 60-minute max forecast horizon.
        beliefs.append(
            TimedBelief(
                sensor=weather_regressor,
                event_start=ts,
                event_value=reg_value,
                source=source_forecaster,
                belief_time=ts - timedelta(minutes=5),
            )
        )

    db.session.add_all(beliefs)
    db.session.commit()

    base_config = {"train-start": "2025-01-01T00:00+00:00"}
    common_params = {
        "model-save-dir": str(tmp_path / "models"),
        "output-path": None,
        "start": "2025-01-08T00:00+00:00",
        "end": "2025-01-09T00:00+00:00",
        "sensor-to-save": None,
        "max-forecast-horizon": "PT1H",
        "forecast-frequency": "PT1H",
        "probabilistic": False,
    }

    pipeline_without_regressor = TrainPredictPipeline(config=base_config)
    returns_without_regressor = pipeline_without_regressor.compute(
        parameters={
            **common_params,
            "sensor": target_without_regressor.id,
        }
    )

    pipeline_with_regressor = TrainPredictPipeline(
        config={
            **base_config,
            "future-regressors": [weather_regressor.id],
        }
    )
    returns_with_regressor = pipeline_with_regressor.compute(
        parameters={
            **common_params,
            "sensor": target_with_regressor.id,
        }
    )

    forecasts_without_regressor = simplify_index(returns_without_regressor[0]["data"])[
        "event_value"
    ].rename("without_regressor")
    forecasts_with_regressor = simplify_index(returns_with_regressor[0]["data"])[
        "event_value"
    ].rename("with_regressor")
    aligned_forecasts = pd.concat(
        [forecasts_without_regressor, forecasts_with_regressor],
        axis=1,
        join="inner",
    )

    assert list(forecasts_without_regressor.index) == list(forecast_index)
    assert list(forecasts_with_regressor.index) == list(forecast_index)
    assert not aligned_forecasts.empty
    assert aligned_forecasts.notna().all(axis=None)
    # First confirm the admissible future covariates affect the forecast at all.
    # The accuracy assertions below check that the effect is beneficial.
    assert (
        aligned_forecasts["without_regressor"]
        .ne(aligned_forecasts["with_regressor"])
        .any()
    ), "Future-regressor run should produce a different forecast because it has admissible future covariates."

    truth = pd.Series(target_future_truth, index=forecast_index, name="truth")
    mae_without_regressor = (
        aligned_forecasts["without_regressor"]
        .reindex(truth.index)
        .sub(truth)
        .abs()
        .mean()
    )
    mae_with_regressor = (
        aligned_forecasts["with_regressor"].reindex(truth.index).sub(truth).abs().mean()
    )
    first_forecast_timestamp = forecast_index[0]
    first_error_without_regressor = abs(
        aligned_forecasts.loc[first_forecast_timestamp, "without_regressor"]
        - truth.loc[first_forecast_timestamp]
    )
    first_error_with_regressor = abs(
        aligned_forecasts.loc[first_forecast_timestamp, "with_regressor"]
        - truth.loc[first_forecast_timestamp]
    )
    assert (
        first_error_with_regressor < first_error_without_regressor
    ), "At the forecast belief-time boundary, the future-regressor run should be more accurate."
    assert mae_with_regressor < mae_without_regressor, (
        "The future-regressor forecast is expected to be more accurate "
        "on this deterministic synthetic dataset."
    )


def _annotation_pipeline(predict_start: datetime) -> BasePipeline:
    """A minimal annotation-only pipeline over three hourly events."""
    target_sensor = type(
        "SensorStub",
        (),
        {"name": "target", "id": 1, "event_resolution": timedelta(hours=1)},
    )()
    return BasePipeline(
        target_sensor=target_sensor,
        future_regressors=[],
        past_regressors=[],
        n_steps_to_predict=1,
        max_forecast_horizon=1,
        forecast_frequency=1,
        event_starts_after=datetime(2025, 1, 7, 23),
        event_ends_before=datetime(2025, 1, 8, 1),
        predict_start=predict_start,
        predict_end=datetime(2025, 1, 8, 1),
        annotation_regressors=[
            {"asset": 1, "annotation_type": "holiday", "name": "holidays"}
        ],
    )


def _run_annotation_split(pipeline, annotation_belief_time, monkeypatch):
    """Split a three-event frame and return the annotation column that reached the model."""
    col = pipeline.annotation_regressor_names[0]
    events = pd.to_datetime(
        [
            "2025-01-07T23:00:00",
            "2025-01-08T00:00:00",
            "2025-01-08T01:00:00",
        ]
    )
    # The middle and last event are annotated; the first is not.
    pipeline._annotation_values[col] = pd.Series([0.0, 1.0, 1.0], index=events)
    pipeline._annotation_belief_times[col] = pd.Series(
        [pd.NaT, annotation_belief_time, annotation_belief_time],
        index=events,
        dtype="datetime64[ns]",
    )

    df = pd.DataFrame(
        [
            {
                "event_start": ts,
                "belief_time": ts + timedelta(hours=1),
                pipeline.target: value,
                col: pipeline._annotation_values[col].loc[ts],
            }
            for ts, value in zip(events, [1.0, None, None])
        ]
    )

    captured = []

    def capture_frame(self, df, sensors, sensor_names, start, end, **kwargs):
        if sensor_names == self.annotation_regressor_names:
            captured.append(df.copy())
        return df

    monkeypatch.setattr(BasePipeline, "detect_and_fill_missing_values", capture_frame)
    pipeline.split_data_all_beliefs(df, is_predict_pipeline=True)
    assert len(captured) == 1
    return captured[0].set_index("event_start")[col]


def test_annotation_regressor_without_belief_time_is_always_known(monkeypatch):
    """Annotations recording no belief time are visible whatever the vantage point.

    This is the case for the holiday calendars written by `flexmeasures add holidays`,
    which store belief_time as NULL.
    """
    pipeline = _annotation_pipeline(predict_start=datetime(2025, 1, 8))
    values = _run_annotation_split(pipeline, pd.NaT, monkeypatch)

    assert values.loc[pd.Timestamp("2025-01-07T23:00:00")] == 0.0
    # Visible in the training window, which the realized-only filter would otherwise hide,
    # and in the forecast horizon.
    assert values.loc[pd.Timestamp("2025-01-08T00:00:00")] == 1.0
    assert values.loc[pd.Timestamp("2025-01-08T01:00:00")] == 1.0


def test_annotation_regressor_belief_time_before_vantage_point_is_visible(monkeypatch):
    """An annotation believed before the forecast is made is used."""
    pipeline = _annotation_pipeline(predict_start=datetime(2025, 1, 8))
    values = _run_annotation_split(
        pipeline, pd.Timestamp("2025-01-06T00:00:00"), monkeypatch
    )

    assert values.loc[pd.Timestamp("2025-01-08T00:00:00")] == 1.0
    assert values.loc[pd.Timestamp("2025-01-08T01:00:00")] == 1.0


def test_annotation_regressor_belief_time_after_vantage_point_is_hidden(monkeypatch):
    """An annotation only believed later must not leak into an earlier forecast."""
    pipeline = _annotation_pipeline(predict_start=datetime(2025, 1, 8))
    values = _run_annotation_split(
        pipeline, pd.Timestamp("2025-01-09T00:00:00"), monkeypatch
    )

    # Not yet known at the vantage point, so the regressor reads 0 rather than 1.
    assert values.loc[pd.Timestamp("2025-01-08T00:00:00")] == 0.0
    assert values.loc[pd.Timestamp("2025-01-08T01:00:00")] == 0.0


def test_model_params_are_merged_over_defaults():
    """Overrides change only the keys they name; the rest keep their defaults."""
    default = CustomLGBM(max_forecast_horizon=1)
    overridden = CustomLGBM(
        max_forecast_horizon=1,
        models_params={"max_depth": 6, "min_child_samples": 10},
    )

    assert default.models_params["max_depth"] == 3
    assert default.models_params["min_child_samples"] == 50

    assert overridden.models_params["max_depth"] == 6
    assert overridden.models_params["min_child_samples"] == 10
    # Untouched keys survive, so a user does not have to restate the whole config.
    assert (
        overridden.models_params["add_encoders"]
        == default.models_params["add_encoders"]
    )
    assert overridden.models_params["random_state"] == 42
    assert overridden.models_params["verbose"] == -1


def test_model_params_can_reach_darts_categorical_covariates():
    """Darts-level keys pass through, which is what a day-type covariate needs."""
    model = CustomLGBM(
        max_forecast_horizon=1,
        models_params={
            "categorical_future_covariates": ["day_type"],
            "min_data_per_group": 20,
        },
    )
    assert model.models_params["categorical_future_covariates"] == ["day_type"]
    assert model.models_params["min_data_per_group"] == 20


@pytest.mark.parametrize(
    ["config", "expected_span", "why"],
    [
        ({}, timedelta(days=30), "the default period applies when nothing is stated"),
        (
            {"train-start": "2025-09-04T17:00:00+02:00"},
            timedelta(days=30),
            "a start on its own says where training may begin, not how much history to use",
        ),
        (
            {
                "train-start": "2025-01-01T00:00:00+01:00",
                "max-training-period": "P366D",
            },
            timedelta(days=366),
            "the deprecated name still says how much history to use",
        ),
        (
            {"train-period": "P7D"},
            timedelta(days=7),
            "a stated period applies on its own",
        ),
        (
            {"train-start": "2025-06-01T00:00:00+02:00", "train-period": "P7D"},
            timedelta(days=7),
            "stating both goes back no further than the period asks for",
        ),
        (
            {"train-start": "2026-09-01T17:00:00+02:00", "train-period": "P30D"},
            timedelta(days=3),
            "stating both goes back no further than the start asks for either",
        ),
        (
            {"train-period": None},
            timedelta(days=30),
            "asking for no period of its own leaves the default to say how much history to use",
        ),
    ],
)
def test_training_window_goes_back_no_further_than_asked_for(
    config, expected_span, why
):
    """Whichever of train-start and train-period asks for less data decides."""
    predict_start = datetime.fromisoformat("2026-09-04T17:00:00+02:00")
    loaded = TrainPredictPipelineConfigSchema().load(config)

    pipeline = TrainPredictPipeline.__new__(TrainPredictPipeline)
    pipeline._config = loaded
    pipeline._parameters = {"predict_start": predict_start}

    train_start, train_end = pipeline._derive_training_period()
    assert train_end == predict_start
    assert train_end - train_start == expected_span, why


def _synthetic_series_and_covariate(n_horizons: int):
    """Build a seasonal target series, and a future covariate that outlasts it.

    Future covariates have to reach past the target series far enough for the longest horizon,
    otherwise darts refuses to predict.
    """
    index = pd.date_range("2025-01-01", periods=600, freq="15min", tz="UTC")
    steps = np.arange(len(index))
    series = TimeSeries.from_times_and_values(
        index, 10 + 3 * np.sin(steps * 2 * np.pi / 96) + np.sin(steps * 2 * np.pi / 17)
    )

    covariate_index = pd.date_range(
        "2025-01-01", periods=len(index) + 4 * n_horizons, freq="15min", tz="UTC"
    )
    covariate_steps = np.arange(len(covariate_index))
    covariate = TimeSeries.from_times_and_values(
        covariate_index, 5 + 1.5 * np.sin(covariate_steps * 2 * np.pi / 96)
    )
    return series, covariate


def test_horizon_sub_models_are_worked_on_concurrently_by_default():
    """The horizons do not depend on each other, so they are fitted and predicted concurrently."""
    model = CustomLGBM(max_forecast_horizon=4)
    assert model.n_jobs == default_n_jobs()
    # Each sub-model stays single-threaded, so the concurrency does not oversubscribe the cores.
    # On a single-core machine there is no concurrency to speak of, and LightGBM keeps the threading instead.
    assert model.models_params["num_threads"] == (1 if default_n_jobs() > 1 else 0)
    # A caller can still override the thread count.
    assert (
        CustomLGBM(
            max_forecast_horizon=4, models_params={"num_threads": 4}
        ).models_params["num_threads"]
        == 4
    )
    # A nonsensical worker count still leaves one worker to do the job.
    assert CustomLGBM(max_forecast_horizon=4, n_jobs=0).n_jobs == 1
    assert CustomLGBM(max_forecast_horizon=4, n_jobs=-5).n_jobs == 1


def test_a_single_core_machine_leaves_the_threading_to_lightgbm(monkeypatch):
    """One core means no horizons to run side by side, so LightGBM should keep its own threading."""
    monkeypatch.setattr(base_model_module, "default_n_jobs", lambda: 1)
    model = CustomLGBM(max_forecast_horizon=4)
    assert model.n_jobs == 1
    assert model.models_params["num_threads"] == 0


@pytest.mark.parametrize("n_jobs", [1, 0, -5])
def test_opting_out_of_concurrency_hands_the_cores_back_to_lightgbm(n_jobs):
    """Without the concurrency, LightGBM's own threading is what should use the cores.

    Single-threading the sub-models only pays off because the horizons run side by side,
    so opting out of one has to opt out of the other as well.
    """
    model = CustomLGBM(max_forecast_horizon=4, n_jobs=n_jobs)
    assert model.n_jobs == 1
    assert (
        model.models_params["num_threads"] == 0
    )  # 0 means LightGBM decides, its own default


def test_predicting_without_a_horizon_says_so():
    """Without a horizon there is no sub-model to predict with, which should be said out loud."""
    model = CustomLGBM(max_forecast_horizon=0)
    series, covariate = _synthetic_series_and_covariate(1)
    with pytest.raises(ValueError, match="without a horizon to forecast for"):
        model.predict(
            series=series, past_covariates=covariate, future_covariates=covariate
        )


def test_concurrent_horizons_forecast_exactly_as_sequential_ones():
    """Working on the horizons concurrently must not move a single forecast value."""
    n_horizons = 12
    series, covariate = _synthetic_series_and_covariate(n_horizons)

    def fitted(n_jobs: int):
        model = CustomLGBM(
            max_forecast_horizon=n_horizons,
            probabilistic=False,
            auto_regressive=False,
            use_past_covariates=True,
            use_future_covariates=True,
            training_sample_count=len(series),
            n_jobs=n_jobs,
        )
        model.fit(series=series, past_covariates=covariate, future_covariates=covariate)
        return model

    predictions = [
        fitted(n_jobs).predict(
            series=series, past_covariates=covariate, future_covariates=covariate
        )
        for n_jobs in (1, 8)
    ]

    # One prediction per horizon, in horizon order, holding the very same values.
    assert len(predictions[0]) == n_horizons
    assert list(predictions[0].time_index) == list(predictions[1].time_index)
    assert np.array_equal(predictions[0].values(), predictions[1].values())


def _forecast_pipeline(config: dict, target_sensor) -> TrainPredictPipeline:
    """A pipeline holding just what resolving its inputs needs."""
    pipeline = TrainPredictPipeline(config=config)
    pipeline._parameters = {"sensor": target_sensor}
    return pipeline


def test_an_auto_entry_describes_the_target_instead_of_adding_a_regressor(
    app, setup_fresh_test_forecast_data, fresh_db
):
    """A config entry naming "auto" says how to read the sensor being forecast.

    The model already learns from that sensor, as its labels and its own lags,
    so the entry says how to read it rather than handing it to the model a second time.
    """
    target_sensor = setup_fresh_test_forecast_data["solar-sensor"]
    regressor_sensor = setup_fresh_test_forecast_data["irradiance-sensor"]
    pipeline = _forecast_pipeline(
        {
            "past-regressors": [
                {
                    "sensor": "auto",
                    "lower": "0 kW",
                    "exclude-source-types": ["scheduler"],
                },
                regressor_sensor.id,
            ]
        },
        target_sensor,
    )

    resolved = pipeline._resolve_inputs()

    assert resolved["past_regressors"] == [regressor_sensor]
    target = pipeline._parameters["sensor"]
    assert isinstance(target, SensorReference)
    assert target.sensor == target_sensor
    assert target.lower == "0 kW"
    assert target.exclude_source_types == ["scheduler"]


def test_naming_the_target_by_id_keeps_it_a_regressor(
    app, setup_fresh_test_forecast_data, fresh_db
):
    """An entry naming the sensor being forecast by its ID is a regressor, not a description of the target.

    Only ``"auto"`` describes the training labels.
    Reading an ID entry as that description would drop a column the config asked for, and would reinterpret its qualifiers:
    the bound here cleans that regressor column, while the labels stay as the parameters give them.
    """
    target_sensor = setup_fresh_test_forecast_data["solar-sensor"]
    pipeline = _forecast_pipeline(
        {"past-regressors": [{"sensor": target_sensor.id, "upper": "20 kW"}]},
        target_sensor,
    )

    resolved = pipeline._resolve_inputs()

    assert len(resolved["past_regressors"]) == 1
    regressor = resolved["past_regressors"][0]
    assert regressor.sensor == target_sensor
    assert regressor.upper == "20 kW"
    assert (
        pipeline._parameters["sensor"] == target_sensor
    ), "the target itself was not qualified"


def test_target_qualifiers_in_the_parameters_move_into_the_config(
    app, setup_fresh_test_forecast_data, fresh_db, caplog
):
    """Qualifiers that a payload still puts on the target move to the config, where the data source records them."""
    target_sensor = setup_fresh_test_forecast_data["solar-sensor"]
    pipeline = TrainPredictPipeline(config={})
    pipeline._parameters = {
        "sensor": SensorReference(sensor=target_sensor, lower="0 kW")
    }

    with caplog.at_level(logging.WARNING):
        pipeline._resolve_inputs()

    assert any("have been moved" in message for message in caplog.messages)
    recorded = TrainPredictPipelineConfigSchema().dump(pipeline._config)
    assert recorded["past-regressors"] == [{"sensor": "auto", "lower": "0 kW"}]
    assert pipeline._parameters["sensor"].lower == "0 kW"


def test_a_payload_that_qualifies_its_target_is_still_queued_rather_than_refused(
    app, clean_redis, setup_fresh_test_forecast_data, fresh_db
):
    """A payload with qualifiers on its target and no source of its own folds and queues, as it always did.

    Refusing one of these depends on an ordering rather than on anything written down:
    `run` resolves the inputs before `_persist_data_source_id` reads the `data_source` property,
    which is what creates a source and so attaches one. Were the two to swap places,
    every such payload would arrive at the refusal with a source attached and be turned away at the front door,
    and the refusal's own test would still pass. This is what says the fold path is still reachable.
    """
    target_sensor = setup_fresh_test_forecast_data["solar-sensor"]
    pipeline = TrainPredictPipeline(config={"train-start": "2025-01-01T00:00:00+00:00"})
    assert pipeline._data_source is None, "nothing has attached a source yet"

    queued = pipeline.compute(
        as_job=True,
        parameters={
            "sensor": {"sensor": target_sensor.id, "lower": "0 kW"},
            "start": "2025-01-08T00:00:00+00:00",
            "end": "2025-01-08T02:00:00+00:00",
            "max-forecast-horizon": "PT1H",
            "forecast-frequency": "PT1H",
        },
    )

    job = app.queues["forecasting"].fetch_job(queued["job_id"])
    assert job is not None, "the payload was queued rather than refused"
    # The fold moved the bound off the parameters' target and into the config as an `auto` entry,
    # which resolving then put back on the target the job runs with. Either way it travelled with the job.
    target = job.kwargs["parameters"]["sensor_id"]
    assert target["sensor"] == target_sensor.id
    assert target["lower"] == "0 kW"


def test_a_stored_forecaster_is_refused_rather_than_run_under_qualifiers_its_source_omits(
    app, setup_fresh_test_forecast_data, fresh_db
):
    """A forecaster set up from an existing source cannot absorb qualifiers: its source already records a config without them.

    Moving them in memory would compute the forecast under qualifiers, and attribute it to a source saying it ran without them,
    which is the gap this release closes. Such a payload is stored, so it would run that way on every recurrence.
    """
    from flexmeasures.data.models.data_sources import DataSource

    target_sensor = setup_fresh_test_forecast_data["solar-sensor"]
    source = DataSource(
        name="Seita",
        type="forecaster",
        model="TrainPredictPipeline",
        version="1",
        attributes={"data_generator": {"config": {}}},
    )
    fresh_db.session.add(source)
    fresh_db.session.flush()

    pipeline = TrainPredictPipeline(config={})
    pipeline._data_source = source
    pipeline._parameters = {
        "sensor": SensorReference(sensor=target_sensor, lower="0 kW")
    }

    with pytest.raises(ValueError) as refusal:
        pipeline._resolve_inputs()

    assert f"data source {source.id}" in str(refusal.value)
    assert "lower" in str(refusal.value)
    # Both ways out are named, as the same refusal reaches an automation and a one-off run reusing a source.
    assert "leave the source out" in str(refusal.value)
    assert "recreate the source" in str(refusal.value)
    # Nothing was moved, so the source still describes what it always did.
    assert TrainPredictPipelineConfigSchema().dump(pipeline._config).get(
        "past-regressors"
    ) in (None, [])


def test_a_forecaster_that_cleans_nothing_records_the_config_it_always_did(
    app, setup_fresh_test_forecast_data, fresh_db
):
    """Resolving must not write anything into the config of a forecaster that qualifies nothing.

    The config is what identifies a forecaster's data source,
    so a forecaster that configures no cleaning has to keep recording what it recorded before, and keep its source with it.
    """
    target_sensor = setup_fresh_test_forecast_data["solar-sensor"]
    regressor_sensor = setup_fresh_test_forecast_data["irradiance-sensor"]
    pipeline = _forecast_pipeline(
        {"past-regressors": [regressor_sensor.id]}, target_sensor
    )
    recorded_before = TrainPredictPipelineConfigSchema().dump(pipeline._config)

    pipeline._resolve_inputs()

    assert TrainPredictPipelineConfigSchema().dump(pipeline._config) == recorded_before
    assert pipeline._parameters["sensor"] == target_sensor


def test_a_forecasters_transient_source_belongs_to_its_organisation(
    app, fresh_db, setup_accounts_fresh_db, setup_generic_asset_types_fresh_db
):
    """The source a forecaster names before anything is saved has to belong to the organisation it computes for.

    An organisation is part of what identifies a source, so a transient source without one is looked up as a source belonging to nobody:
    it does not find the forecaster's own source, and `refresh_data_source` creates an unowned one beside it.
    Forecasts would then be recorded under a source that says it belongs to no organisation, and a `source-account` filter would stop matching them.
    No existing forecasting test sees this, because `setup_fresh_test_forecast_data` builds its assets without an organisation;
    this one has to own its asset to say anything at all.
    """
    prosumer = setup_accounts_fresh_db["Prosumer"]
    asset = Asset(
        name="owned site",
        generic_asset_type=setup_generic_asset_types_fresh_db["battery"],
        account_id=prosumer.id,
    )
    fresh_db.session.add(asset)
    fresh_db.session.flush()
    sensor = Sensor(
        name="owned power", generic_asset=asset, event_resolution=timedelta(hours=1)
    )
    fresh_db.session.add(sensor)
    fresh_db.session.flush()

    pipeline = TrainPredictPipeline(config={})
    pipeline._parameters = {"sensor": sensor}
    assert pipeline._data_source is None, "nothing has attached a source yet"

    # The account rather than the account_id: the source is transient, so its foreign key is only populated on a flush.
    assert pipeline.forecast_source().account == prosumer


def test_instantaneous_past_regressor_is_realized_when_recorded_at_its_instant(
    monkeypatch,
):
    """A reading recorded at the instant it describes counts as realized, but only for an instantaneous regressor.

    For a regressor with a resolution, a belief recorded at its event's start is still a forecast.
    """
    target_sensor = type(
        "SensorStub",
        (),
        {"name": "target", "id": 1, "event_resolution": timedelta(hours=1)},
    )()
    instantaneous_regressor = type(
        "SensorStub",
        (),
        {"name": "thermometer", "id": 2, "event_resolution": timedelta(0)},
    )()
    hourly_regressor = type(
        "SensorStub",
        (),
        {"name": "meter", "id": 3, "event_resolution": timedelta(hours=1)},
    )()

    pipeline = BasePipeline(
        target_sensor=target_sensor,
        future_regressors=[],
        past_regressors=[instantaneous_regressor, hourly_regressor],
        n_steps_to_predict=1,
        max_forecast_horizon=1,
        forecast_frequency=1,
        event_starts_after=datetime(2025, 1, 8, 9),
        event_ends_before=datetime(2025, 1, 8, 10),
    )
    instantaneous, hourly = pipeline.past_regressors
    event_start = pd.Timestamp("2025-01-08T09:00:00")

    df = pd.DataFrame(
        [
            {
                "event_start": event_start,
                "belief_time": event_start,
                pipeline.target: None,
                instantaneous: 5.0,
                hourly: 7.0,
            },
            {
                "event_start": event_start,
                "belief_time": event_start + pd.Timedelta(hours=1),
                pipeline.target: 1.0,
                instantaneous: None,
                hourly: None,
            },
        ]
    )

    captured_past_frames = []

    def capture_frame(self, df, sensors, sensor_names, start, end, **kwargs):
        if sensor_names == self.past_regressors:
            captured_past_frames.append(df.copy())
        return df

    monkeypatch.setattr(BasePipeline, "detect_and_fill_missing_values", capture_frame)

    pipeline.split_data_all_beliefs(df)

    selected = captured_past_frames[0].set_index("event_start")
    assert selected.loc[event_start, instantaneous] == 5.0
    assert pd.isna(selected.loc[event_start, hourly])


@pytest.mark.parametrize(
    [
        "event_resolution",
        "knowledge_horizon",
        "recorded_after_event_start",
        "is_realized",
    ],
    [
        # Instantaneous measurements, recorded at the instant they describe
        (timedelta(0), None, lambda event_start: timedelta(0), True),
        # Day-ahead prices, known from noon the day before, and recorded an hour later
        (
            timedelta(hours=1),
            (x_days_ago_at_y_oclock, {"x": 1, "y": 12, "z": "Europe/Amsterdam"}),
            lambda event_start: (
                event_start.tz_convert("Europe/Amsterdam").normalize()
                - pd.Timedelta(hours=11)
                - event_start
            ),
            True,
        ),
        # Hourly measurements recorded halfway through their event, which are still forecasts
        (timedelta(hours=1), None, lambda event_start: timedelta(minutes=30), False),
    ],
    ids=["instantaneous", "day-ahead", "mid-event"],
)
def test_past_regressor_beliefs_are_realized_by_their_knowledge_horizon(
    app,
    fresh_db,
    setup_fresh_test_forecast_data,
    monkeypatch,
    event_resolution,
    knowledge_horizon,
    recorded_after_event_start,
    is_realized,
):
    """A past regressor's beliefs reach the model once they are realized, as their sensor's knowledge horizon defines it."""
    solar = setup_fresh_test_forecast_data["solar-sensor-1"]
    regressor = Sensor(
        name="regressor",
        generic_asset=solar.generic_asset,
        unit=solar.unit,
        event_resolution=event_resolution,
        **({"knowledge_horizon": knowledge_horizon} if knowledge_horizon else {}),
    )
    fresh_db.session.add(regressor)
    for belief in fresh_db.session.scalars(
        select(TimedBelief).filter_by(sensor_id=solar.id)
    ).all():
        event_start = pd.Timestamp(belief.event_start)
        fresh_db.session.add(
            TimedBelief(
                sensor=regressor,
                source=belief.source,
                event_start=event_start,
                belief_time=event_start + recorded_after_event_start(event_start),
                event_value=belief.event_value,
            )
        )
    fresh_db.session.flush()

    rows_and_values = []
    fill_missing_values = BasePipeline._fill_missing_values

    def count_values(self, data, sensor, sensor_name, *args, **kwargs):
        if sensor.id == regressor.id:
            rows_and_values.append((len(data), int(data[sensor_name].notna().sum())))
        return fill_missing_values(self, data, sensor, sensor_name, *args, **kwargs)

    monkeypatch.setattr(BasePipeline, "_fill_missing_values", count_values)

    TrainPredictPipeline(
        config={
            "past-regressors": [regressor.id],
            "train-start": "2025-01-01T00:00+02:00",
        }
    ).compute(
        parameters={
            "sensor": setup_fresh_test_forecast_data["solar-sensor"].id,
            "output-path": None,
            "start": "2025-01-08T00:00+02:00",
            "end": "2025-01-09T00:00+02:00",
            "max-forecast-horizon": "PT1H",
            "forecast-frequency": "PT24H",
            "probabilistic": False,
        }
    )

    assert rows_and_values
    for rows, values in rows_and_values:
        assert values == (rows if is_realized else 0)


def test_future_regressor_keeps_day_ahead_prices_known_before_the_forecast(
    app, fresh_db, setup_fresh_test_forecast_data, monkeypatch
):
    """Day-ahead prices are realized once published, so those published before a forecast is made are used as future values, also for events after the training window."""
    solar = setup_fresh_test_forecast_data["solar-sensor-1"]
    prices = Sensor(
        name="day-ahead prices",
        generic_asset=solar.generic_asset,
        unit="EUR/MWh",
        event_resolution=timedelta(hours=1),
        knowledge_horizon=(
            x_days_ago_at_y_oclock,
            {"x": 1, "y": 12, "z": "Europe/Amsterdam"},
        ),
    )
    fresh_db.session.add(prices)
    beliefs = fresh_db.session.scalars(
        select(TimedBelief).filter_by(sensor_id=solar.id)
    ).all()
    # Also publish the prices of the day that is forecast
    for days_later in (0, 1):
        for belief in beliefs:
            event_start = pd.Timestamp(belief.event_start) + pd.Timedelta(
                days=days_later
            )
            published = event_start.tz_convert(
                "Europe/Amsterdam"
            ).normalize() - pd.Timedelta(hours=11)
            if days_later and event_start < pd.Timestamp("2025-01-08T00:00+00:00"):
                continue
            fresh_db.session.add(
                TimedBelief(
                    sensor=prices,
                    source=belief.source,
                    event_start=event_start,
                    belief_time=published,
                    event_value=belief.event_value,
                )
            )
    fresh_db.session.flush()

    future_values = []
    fill_missing_values = BasePipeline._fill_missing_values

    def collect_values(self, data, sensor, sensor_name, *args, **kwargs):
        if sensor.id == prices.id:
            future_values.append(data.set_index("event_start")[sensor_name])
        return fill_missing_values(self, data, sensor, sensor_name, *args, **kwargs)

    monkeypatch.setattr(BasePipeline, "_fill_missing_values", collect_values)

    TrainPredictPipeline(
        config={
            "future-regressors": [prices.id],
            "train-start": "2025-01-01T00:00+02:00",
        }
    ).compute(
        parameters={
            "sensor": setup_fresh_test_forecast_data["solar-sensor"].id,
            "output-path": None,
            "start": "2025-01-08T00:00+02:00",
            "end": "2025-01-09T00:00+02:00",
            "max-forecast-horizon": "PT1H",
            "forecast-frequency": "PT24H",
            "probabilistic": False,
        }
    )

    # Every event has a price, also those after 21:00 UTC, the last event the model trains on
    assert future_values
    for values in future_values:
        assert values.notna().all()
        assert values.index.max() > pd.Timestamp("2025-01-07T21:00")


def test_importing_the_train_pipeline_does_not_mute_all_warnings():
    """Importing the training pipeline adds no filter that ignores every warning in the process."""
    # A fresh interpreter, because this test session has imported the module already.
    # Libraries such as numpy and pandas add narrow filters on import, so only a blanket ignore counts.
    code = (
        "import warnings; before = list(warnings.filters); "
        "import flexmeasures.data.models.forecasting.pipelines.train; "
        "added = [f for f in warnings.filters if f not in before]; "
        "print([f for f in added if f[0] == 'ignore' and f[1] is None and f[2] is Warning and f[3] is None])"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip().splitlines()[-1] == "[]"


def test_training_mutes_warnings_only_while_fitting():
    """Warnings raised while fitting are silenced, and warnings raised afterwards still come through."""

    class NoisyModel:
        def fit(self, **kwargs):
            warnings.warn("raised while fitting", UserWarning)

    pipeline = TrainPipeline.__new__(TrainPipeline)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        pipeline.train_model(NoisyModel(), None, None, None)
        warnings.warn("raised after fitting", UserWarning)

    assert [str(w.message) for w in caught] == ["raised after fitting"]


class ConstantModel(BaseModel):
    """A stand-in model that forecasts the same value for every horizon, to see which model a forecaster runs."""

    file_tag = "constant"
    value = 42.0

    def _setup(self) -> None:
        self.fitted_on = None

    def fit(self, series, past_covariates, future_covariates) -> None:
        self.fitted_on = len(series)

    def predict(self, series, past_covariates, future_covariates, num_samples=500):
        index = pd.date_range(
            series.end_time() + series.freq,
            periods=self.max_forecast_horizon,
            freq=series.freq,
        )
        return TimeSeries.from_times_and_values(
            index, np.full(self.max_forecast_horizon, self.value)
        )


def test_train_predict_pipeline_forecasts_with_the_model_its_config_names(
    app,
    setup_fresh_test_forecast_data,
    monkeypatch,
    tmp_path,
):
    """The config's model field decides which model is trained, and names the file it is kept in."""
    monkeypatch.setitem(
        custom_models.MODEL_REGISTRY,
        "ConstantModel",
        f"{__name__}:ConstantModel",
    )
    sensor = setup_fresh_test_forecast_data["solar-sensor"]
    pipeline = TrainPredictPipeline(
        config={"train-start": "2025-01-01T00:00+00:00", "model": "ConstantModel"}
    )
    returns = pipeline.compute(
        parameters={
            "sensor": sensor.id,
            "model-save-dir": str(tmp_path / "models"),
            "output-path": None,
            "start": "2025-01-08T00:00+00:00",
            "end": "2025-01-08T03:00+00:00",
            "max-forecast-horizon": "PT3H",
            "forecast-frequency": "PT3H",
            "probabilistic": False,
            "dry-run": True,
        }
    )

    forecasts = returns[0]["data"]
    assert len(forecasts) == 3
    assert (forecasts["event_value"] == ConstantModel.value).all()
    (kept_model,) = (tmp_path / "models").iterdir()
    assert kept_model.name.endswith("-constant.pkl")


class GapReadingModel(ConstantModel):
    """A stand-in model that reads missing values itself."""

    file_tag = "gap-reading"
    reads_missing_values = True


@pytest.mark.parametrize(
    "model_class, expect_missing",
    [(GapReadingModel, 6), (ConstantModel, 0)],
)
def test_a_model_a_plugin_registers_can_read_gaps_as_missing(
    app, fresh_db, setup_fresh_test_forecast_data, model_class, expect_missing
):
    """A model registered with ``register_model``, as a plugin would, is trained when its config names it.

    If it says it reads missing values, it gets the gaps in the target's history as NaN, rather than interpolated;
    other models still get them filled.
    """
    sensor = setup_fresh_test_forecast_data["solar-sensor"]
    # A 6-hour gap in the target's history
    fresh_db.session.execute(
        sa_delete(TimedBelief).where(
            TimedBelief.sensor_id == sensor.id,
            TimedBelief.event_start >= pd.Timestamp("2025-01-04T00:00+00:00"),
            TimedBelief.event_start < pd.Timestamp("2025-01-04T06:00+00:00"),
        )
    )
    fresh_db.session.flush()

    name = f"Plugin{model_class.__name__}"
    custom_models.register_model(name, f"{__name__}:{model_class.__name__}")
    fitted = []
    fit = model_class.fit

    def record_fit(self, series, past_covariates, future_covariates):
        fit(self, series, past_covariates, future_covariates)
        fitted.append(int(np.isnan(series.values()).sum()))

    try:
        model_class.fit = record_fit
        returns = TrainPredictPipeline(
            config={"train-start": "2025-01-01T00:00+00:00", "model": name}
        ).compute(
            parameters={
                "sensor": sensor.id,
                "output-path": None,
                "start": "2025-01-08T00:00+00:00",
                "end": "2025-01-08T03:00+00:00",
                "max-forecast-horizon": "PT3H",
                "forecast-frequency": "PT3H",
                "probabilistic": False,
                "dry-run": True,
            }
        )
    finally:
        model_class.fit = fit
        custom_models.MODEL_REGISTRY.pop(name)

    assert (returns[0]["data"]["event_value"] == ConstantModel.value).all()
    assert fitted == [expect_missing], (
        "Expected the model that reads missing values to get the 6-hour gap as NaN, "
        "and any other model to get it filled."
    )


@pytest.mark.parametrize(
    "fill_target_gaps, expected_tail",
    [(False, [104.0, np.nan, np.nan]), (True, [102.0, 103.0, 104.0])],
)
def test_a_past_regressor_is_not_extended_for_a_model_that_reads_gaps(
    fill_target_gaps, expected_tail
):
    """A past regressor that ends 2 hours before the predictions has those hours missing for a model that reads missing values, and is delayed for any other model.

    Either way, a gap within its history is interpolated.
    """
    target_sensor, load = (
        type(
            "SensorStub",
            (),
            {"name": name, "id": i, "event_resolution": timedelta(hours=1)},
        )()
        for i, name in enumerate(("target", "load"), start=1)
    )
    pipeline = BasePipeline(
        target_sensor=target_sensor,
        future_regressors=[],
        past_regressors=[load],
        n_steps_to_predict=1,
        max_forecast_horizon=1,
        forecast_frequency=1,
        event_starts_after=datetime(2025, 1, 8, 0),
        event_ends_before=datetime(2025, 1, 8, 7),
        fill_target_gaps=fill_target_gaps,
    )
    (load_column,) = pipeline.past_regressors
    df = pd.DataFrame(
        {
            "event_start": pd.date_range("2025-01-08T00:00:00", periods=7, freq="h"),
            "belief_time": pd.Timestamp("2025-01-08T07:00:00"),
            pipeline.target: np.arange(7.0),
            load_column: [100.0, 101.0, np.nan, 103.0, 104.0, np.nan, np.nan],
        }
    )

    past_covariates, _, _, _ = pipeline.split_data_all_beliefs(df)

    values = past_covariates[0].values()[:, 0]
    np.testing.assert_array_equal(values[-3:], expected_tail)
    assert not np.isnan(values[:-2]).any()
