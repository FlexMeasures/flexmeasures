from __future__ import annotations

import logging
import os
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any, Callable

from darts import TimeSeries

from flexmeasures.data.models.forecasting.utils import negative_to_zero


def default_n_jobs() -> int:
    """Number of horizon sub-models to fit or predict at the same time.

    A long forecast horizon on a high-resolution sensor creates hundreds of sub-models, one per horizon.
    Nothing is shared between them, so they are worked on concurrently.
    Each sub-model is expected to run single-threaded, which keeps the total thread count at one per core.
    """
    return os.cpu_count() or 1


def resolve_n_jobs(n_jobs: int | None) -> int:
    """Settle how many horizon sub-models to work on at the same time.

    ``None`` asks for the default, and anything below 1 still leaves one worker to do the job.
    Subclasses call this when they need the answer before handing it to ``BaseModel``,
    for instance to decide how many threads to give each sub-model.
    """
    return max(1, n_jobs if n_jobs is not None else default_n_jobs())


class BaseModel(ABC):
    """
    Base model for multi-horizon forecasting.

    This class serves as a foundation for forecasting models that predict multiple time steps into the future.
    It supports probabilistic forecasting.

    Design principles for forecasting pipeline:
    - This design follows the *fixed viewpoint forecasting* paradigm: each forecasting cycle retrains
      the model(s) on an extended training window, then generates predictions.
    - A **cycle** consists of training on a chosen window of historical data (the train period),
      followed by generating forecasts over the **predict period**.
    - `self.models` typically stores one model per forecast horizon, so that each step into the future
      can be predicted independently. This is why a dependency exists between `self.max_forecast_horizon`
      and the number of models.
    - Each model must implement both `fit()` and `predict()`.
    - `self._setup()` is called during initialization to prepare these models (subclasses must implement it).
    - Parameters are validated by `ForecasterParametersSchema`, which is also a good place to learn more
      about configuration and expected inputs.

    Attributes:
        max_forecast_horizon (int): Maximum forecast horizon, indicating the number of steps ahead to predict.
        probabilistic (bool): Whether the model produces probabilistic forecasts.

    Note:
        Predictions from this model (or its subclasses) will never yield negative values if
        `ensure_positive=True`, as any negative predictions are automatically set to zero.
    """

    max_forecast_horizon: int
    probabilistic: bool

    # Short name used in the file name of a model kept with model-save-dir.
    file_tag: str = "model"

    # Whether the model reads gaps (NaN) in the target's history itself; if not, the pipeline fills them (by interpolation) before handing the history over.
    # Such a model also gets a past regressor's values only up to its last known one, rather than shifted to line up with the predictions.
    reads_missing_values: bool = False

    @classmethod
    def from_pipeline(
        cls,
        *,
        max_forecast_horizon: int,
        probabilistic: bool,
        auto_regressive: bool,
        use_past_covariates: bool,
        use_future_covariates: bool,
        ensure_positive: bool,
        model_params: dict | None,
        sensor_resolution: timedelta,
        training_sample_count: int,
    ) -> BaseModel:
        """Set up the model the way the training pipeline asks for it.

        The pipeline calls this for whichever model the forecaster config names,
        so a model that needs more than the common arguments (e.g. lags derived from the sensor resolution) overrides it.
        By default, the config's model params are passed on as keyword arguments.

        :param max_forecast_horizon:  Number of sensor-resolution steps to forecast.
        :param probabilistic:         Whether to forecast quantiles rather than a single value.
        :param auto_regressive:       Whether the forecast is based on the target's history alone.
        :param use_past_covariates:   Whether past regressors are passed to fit and predict.
        :param use_future_covariates: Whether future regressors are passed to fit and predict.
        :param ensure_positive:       Whether to clip negative forecasts to zero.
        :param model_params:          The config's ``model-params``.
        :param sensor_resolution:     Event resolution of the sensor being forecast.
        :param training_sample_count: Number of target values in the training window.
        """
        return cls(
            max_forecast_horizon=max_forecast_horizon,
            probabilistic=probabilistic,
            auto_regressive=auto_regressive,
            use_past_covariates=use_past_covariates,
            use_future_covariates=use_future_covariates,
            ensure_positive=ensure_positive,
            **(model_params or {}),
        )

    def __init__(
        self,
        max_forecast_horizon: int,
        probabilistic: bool,
        auto_regressive: bool,
        use_past_covariates: bool,
        use_future_covariates: bool,
        ensure_positive: bool = False,
        n_jobs: int | None = None,
        *args,
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.models = []
        self.max_forecast_horizon = max_forecast_horizon
        self.probabilistic = probabilistic
        self.auto_regressive = auto_regressive
        self.use_past_covariates = use_past_covariates
        self.use_future_covariates = use_future_covariates
        self.ensure_positive = ensure_positive
        self.n_jobs = resolve_n_jobs(n_jobs)
        self._setup()

    @abstractmethod
    def _setup(self) -> None:
        """
        Set up the forecasting models.

        Subclasses must implement this method to populate `self.models`.
        Typically, one model is created per forecast horizon (up to `self.max_forecast_horizon`).
        These models must provide `fit()` and `predict()` methods compatible with darts TimeSeries.
        """
        pass

    def get_models(self) -> list:
        return self.models

    def fit(
        self,
        series: TimeSeries,
        past_covariates: TimeSeries,
        future_covariates: TimeSeries,
    ) -> None:
        logging.debug("Training base model")

        def fit_one(model):
            model.fit(
                series=series,
                past_covariates=past_covariates,
                future_covariates=future_covariates,
            )

        self._map_over_horizons(fit_one)
        logging.debug("Base model trained successfully")

    def _map_over_horizons(self, work: Callable[[Any], Any]) -> list:
        """Do something with every horizon sub-model, concurrently where that helps.

        :param work: what to do with one sub-model, called once per horizon with that sub-model,
                     for instance fitting it or asking it for a prediction.
        :returns:    what ``work`` returned, in horizon order, whether or not threads were used.

        The sub-models share no state, so that order is the only thing concurrency could disturb.
        """
        models = self.models[: self.max_forecast_horizon]
        if self.n_jobs == 1 or len(models) < 2:
            return [work(model) for model in models]
        with ThreadPoolExecutor(max_workers=min(self.n_jobs, len(models))) as pool:
            return list(pool.map(work, models))

    def predict(
        self,
        series: TimeSeries,
        past_covariates: TimeSeries,
        future_covariates: TimeSeries,
        num_samples=500,
    ) -> TimeSeries:
        optional_params = {"num_samples": num_samples} if self.probabilistic else {}

        def predict_one(model):
            y_pred = model.predict(
                n=1,
                series=series,
                past_covariates=past_covariates,
                future_covariates=future_covariates,
                **optional_params,
            )
            if self.ensure_positive:
                # Meant to be deprecated in favour of the forecaster's `lower` bound,
                # which says the same thing in config instead of hiding it inside the model.
                y_pred = y_pred.map(negative_to_zero)
            return y_pred

        # Predictions come back in horizon order, so they append into one series just as they did when predicted in a loop.
        y_preds_per_horizon = self._map_over_horizons(predict_one)
        if not y_preds_per_horizon:
            raise ValueError(
                f"Cannot forecast without a horizon to forecast for: max_forecast_horizon is {self.max_forecast_horizon}, so no sub-model was set up."
            )
        y_preds = y_preds_per_horizon[0]
        for y_pred in y_preds_per_horizon[1:]:
            y_preds = y_preds.append(other=y_pred)
        return y_preds
