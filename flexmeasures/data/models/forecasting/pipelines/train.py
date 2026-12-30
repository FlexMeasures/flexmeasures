from __future__ import annotations

import os
import pickle
import warnings
import logging
from datetime import datetime, timedelta

from darts import TimeSeries

from flexmeasures import Sensor
from flexmeasures.data.models.forecasting.exceptions import NotEnoughDataException
from flexmeasures.data.models.forecasting.custom_models.base_model import BaseModel
from flexmeasures.data.models.forecasting.custom_models.lgbm_model import (
    CustomLGBM,
    DEFAULT_SEASONAL_LAGS_STEPS,
)
from flexmeasures.data.models.forecasting.pipelines.base import BasePipeline
from flexmeasures.data.schemas.sensors import SensorReference


def derive_daily_lag_steps(
    sensor_resolution: timedelta, fallback_lag_steps: int = 24
) -> int:
    """Return a daily lag in sensor-resolution steps, if one exists."""
    one_day = timedelta(days=1)
    if one_day % sensor_resolution == timedelta(0):
        return max(int(one_day / sensor_resolution), 1)
    logging.warning(
        "Sensor resolution %s does not evenly divide one day. Falling back to "
        "%s seasonal lag steps.",
        sensor_resolution,
        fallback_lag_steps,
    )
    return fallback_lag_steps


class TrainPipeline(BasePipeline):
    def __init__(
        self,
        future_regressors: list[Sensor | SensorReference],
        past_regressors: list[Sensor | SensorReference],
        target_sensor: Sensor | SensorReference,
        model_save_dir: str | None,
        n_steps_to_predict: int,
        max_forecast_horizon: int,
        forecast_frequency: int = 1,
        event_starts_after: datetime | None = None,
        event_ends_before: datetime | None = None,
        save_belief_time: datetime | None = None,
        beliefs_before: datetime | None = None,
        regressors_known_until: datetime | None = None,
        probabilistic: bool = False,
        ensure_positive: bool = False,
        missing_threshold: float = 1.0,
        annotation_regressors: list[dict] | None = None,
        model_params: dict | None = None,
    ) -> None:
        """
        Initialize the TrainPipeline.

        :param sensors: Dictionary mapping custom regressor names to sensor IDs.
        :param past_regressors: List of sensors or sensor references serving as past regressors.
        :param future_regressors: List of sensors or sensor references serving as future regressors.
        :param target: Custom target name.
        :param model_save_dir: Directory to also keep the trained model in, as a file; None (the default for a forecast) keeps no file.
        :param n_steps_to_predict: Number of steps of 1 resolution to predict into the future.
        :param max_forecast_horizon: Maximum forecast horizon in steps of 1 resolution.
        :param event_starts_after: Only consider events starting after this time.
        :param event_ends_before: Only consider events ending before this time.
        :param forecast_frequency: Frequency of the forecast in hours.
        :param regressors_known_until: Up to when the first viewpoint may read beliefs about its regressors. Defaults to where its target's history ends.
        :param probabilistic: Whether to use a probabilistic model.
        :param ensure_positive: Whether to ensure that predictions are positive.
        :param missing_threshold: Max fraction of missing data allowed before failure. Missing data under the threshold will be filled with our interpolation methods.
        :param model_params: LightGBM parameter overrides, merged over the model's defaults.
        """
        self.model_save_dir = model_save_dir
        self.probabilistic = probabilistic
        self.model_params = model_params
        self.auto_regressive = (
            True
            if not past_regressors
            and not future_regressors
            and not annotation_regressors
            else False
        )
        self.ensure_positive = ensure_positive
        super().__init__(
            future_regressors=future_regressors,
            past_regressors=past_regressors,
            target_sensor=target_sensor,
            n_steps_to_predict=n_steps_to_predict,
            max_forecast_horizon=max_forecast_horizon,
            event_starts_after=event_starts_after,
            event_ends_before=event_ends_before,
            save_belief_time=save_belief_time,
            beliefs_before=beliefs_before,
            regressors_known_until=regressors_known_until,
            forecast_frequency=forecast_frequency,
            missing_threshold=missing_threshold,
            annotation_regressors=annotation_regressors,
        )

    def train_model(
        self,
        model,
        future_covariates: TimeSeries,
        past_covariates: TimeSeries,
        y_train: TimeSeries,
    ):
        """
        Trains the specified model using the provided training data.
        """
        logging.debug(f"Training model {model.__class__.__name__}")

        try:
            # Keep library warnings from training out of the logs, but only while fitting:
            # a module-level filter would mute every warning for the rest of the process.
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                model.fit(
                    series=y_train,
                    past_covariates=past_covariates,
                    future_covariates=future_covariates,
                )
        except ValueError as e:
            if (
                "do not share any common times for which features can be created"
                in str(e)
            ):
                raise NotEnoughDataException(
                    "Not enough training data for the requested forecast horizon. "
                    "Upload more historical data or choose a shorter forecast duration."
                ) from e
            raise
        logging.debug("Model trained successfully")
        return model

    def save_model(self, model, model_name: str):
        """
        Keep the trained model as a file in the model_save_dir, as asked for.
        """
        model_save_path = os.path.join(self.model_save_dir, model_name)
        # Ensure the directory exists
        os.makedirs(self.model_save_dir, exist_ok=True)
        with open(model_save_path, "wb") as file:
            pickle.dump(model, file)
        logging.debug(f"Model and metadata saved successfully to {model_save_path}")

    def run(self, counter: int) -> BaseModel:
        """
        Runs the training pipeline, and returns the trained model.

        This function loads the data, splits it into training and testing sets, and trains a model on the training set.
        The model is handed back in memory, so nothing needs to be written to disk to predict with it.
        It is also kept as a file only when a model_save_dir was given.
        """
        df = self.load_data_all_beliefs()
        past_covariates_list, future_covariates_list, y_train_list, _ = (
            self.split_data_all_beliefs(df)
        )
        past_covariates = past_covariates_list[0] if past_covariates_list else None
        future_covariates = (
            future_covariates_list[0] if future_covariates_list else None
        )
        y_train = y_train_list[0]

        models = {
            f"sensor_{self.target_sensor.id}-cycle_{counter}-lgbm.pkl": CustomLGBM(
                max_forecast_horizon=self.max_forecast_horizon,
                probabilistic=self.probabilistic,
                auto_regressive=self.auto_regressive,
                use_past_covariates=past_covariates_list is not None,
                use_future_covariates=future_covariates_list is not None,
                ensure_positive=self.ensure_positive,
                seasonal_lags_steps=[
                    derive_daily_lag_steps(self.target_sensor.event_resolution),
                    *DEFAULT_SEASONAL_LAGS_STEPS,
                ],
                training_sample_count=len(y_train),
                models_params=self.model_params,
            )
        }

        for model_name, model in models.items():
            trained_model = self.train_model(
                model=model,
                future_covariates=future_covariates,
                past_covariates=past_covariates,
                y_train=y_train,
            )
            if self.model_save_dir is not None:
                self.save_model(trained_model, model_name)
        return trained_model
