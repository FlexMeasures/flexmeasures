from __future__ import annotations

import logging
from datetime import timedelta

from flexmeasures.data.models.forecasting.custom_models.base_model import (
    BaseModel,
    resolve_n_jobs,
)
from flexmeasures.data.models.forecasting.exceptions import NotEnoughDataException

DEFAULT_SEASONAL_LAGS_STEPS = [1, 24]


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


class CustomLGBM(BaseModel):
    """
    Multi-horizon forecasting model using LightGBM.

    This class implements a forecasting model that utilizes LightGBM (LGBM) for multi-horizon forecasting.
    It inherits from BaseModel and is designed to forecast multiple horizons into the future based on
    the provided maximum forecast horizon.


    Attributes:
        max_forecast_horizon (int): The maximum number of hours into the future for forecasting.
        probabilistic (bool): Flag indicating whether the model is probabilistic.
        models (List): List to hold multiple LGBM models.
    """

    __version__ = "1"
    __author__ = "Seita"

    file_tag = "lgbm"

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
    ) -> CustomLGBM:
        """Set up LightGBM with seasonal lags of one day in the sensor's resolution, besides the default lags.

        The config's model params are LightGBM parameter overrides, see ``models_params`` in ``__init__``.
        """
        return cls(
            max_forecast_horizon=max_forecast_horizon,
            probabilistic=probabilistic,
            auto_regressive=auto_regressive,
            use_past_covariates=use_past_covariates,
            use_future_covariates=use_future_covariates,
            ensure_positive=ensure_positive,
            seasonal_lags_steps=[
                derive_daily_lag_steps(sensor_resolution),
                *DEFAULT_SEASONAL_LAGS_STEPS,
            ],
            training_sample_count=training_sample_count,
            models_params=model_params,
        )

    def __init__(
        self,
        max_forecast_horizon: int = 48,
        probabilistic: bool = True,
        models_params: dict | None = None,
        auto_regressive: bool = True,
        use_past_covariates: bool = False,
        use_future_covariates: bool = False,
        ensure_positive: bool = False,
        seasonal_lags_steps: list[int] | None = None,
        training_sample_count: int | None = None,
        min_samples_per_horizon: int = 2,
        n_jobs: int | None = None,
    ) -> None:
        """
        Initialize the LightGBM forecasting model.

        :param max_forecast_horizon: Maximum number of sensor-resolution steps to forecast.
        :param probabilistic: Whether to configure LightGBM for quantile predictions.
        :param models_params: LightGBM parameter overrides, merged over the defaults below.
                              Pass only the keys you want to change; anything you leave out keeps its default.
                              Keys are handed to :class:`darts.models.LightGBMModel`,
                              so besides LightGBM's own parameters this also reaches Darts' ``add_encoders`` and ``categorical_future_covariates``.
        :param auto_regressive: Whether the target history should provide autoregressive features.
        :param use_past_covariates: Whether past covariates are used for fitting and prediction.
        :param use_future_covariates: Whether future covariates are used for fitting and prediction.
        :param ensure_positive: Whether negative predictions should be clipped to zero.
        :param seasonal_lags_steps: Candidate seasonal lag steps to keep if enough training samples remain. Include 1 in the list to account for the most recent observation (recommended).
        :param training_sample_count: Optional number of target training samples, used to decide which lags are eligible.
        :param min_samples_per_horizon: Minimum training rows required for each horizon model.
        :param n_jobs: How many horizon sub-models to fit or predict at the same time. Defaults to one per core.
        """
        # Resolved here rather than in BaseModel, because the thread count below depends on it.
        n_jobs = resolve_n_jobs(n_jobs)
        self.models_params = {
            "output_chunk_length": 1,
            "likelihood": "quantile",
            "quantiles": [0.1, 0.5, 0.9] if probabilistic else [0.5],
            "random_state": 42,
            "max_depth": 3,
            "min_child_samples": 50,
            "add_encoders": {
                "cyclic": {
                    "future": [
                        "hour",
                        "dayofweek",
                    ]
                }  # Cyclic features handled by Darts library
            },
            "verbose": -1,
            # How a sub-model should thread depends on whether the horizons run side by side.
            # Fitted concurrently, each sub-model takes one thread, so the cores are not oversubscribed;
            # fitted one after another, LightGBM's own threading is what uses those cores, so leave it at its default.
            # Single-threading the sub-models without the concurrency is the worst of both, and measurably slower.
            "num_threads": (
                1 if n_jobs > 1 else 0
            ),  # 0 lets LightGBM pick, which is its default
        }
        if models_params:
            # A shallow merge, so overriding one key of e.g. add_encoders means
            # restating that whole mapping rather than silently half-replacing it.
            self.models_params.update(models_params)
        if min_samples_per_horizon < 1:
            raise ValueError("min_samples_per_horizon must be at least 1.")

        if seasonal_lags_steps is None:
            seasonal_lags_steps = DEFAULT_SEASONAL_LAGS_STEPS
        self.seasonal_lags_steps = self._validate_lag_candidates(seasonal_lags_steps)
        self.training_sample_count = training_sample_count
        self.min_samples_per_horizon = min_samples_per_horizon
        super().__init__(
            max_forecast_horizon=max_forecast_horizon,
            probabilistic=probabilistic,
            auto_regressive=auto_regressive,
            use_past_covariates=use_past_covariates,
            use_future_covariates=use_future_covariates,
            ensure_positive=ensure_positive,
            n_jobs=n_jobs,
        )

    @staticmethod
    def _validate_lag_candidates(
        seasonal_lags_steps: list[int],
    ) -> list[int]:
        """Validate lag candidates and return them without duplicates."""
        if any(lag_steps < 1 for lag_steps in seasonal_lags_steps):
            raise ValueError("seasonal_lags_steps values must be at least 1.")
        return list(dict.fromkeys(seasonal_lags_steps))

    def _filter_eligible_lags_for_horizon(self, horizon: int) -> list[int]:
        """Keep lag candidates that leave enough samples for this horizon."""
        if self.training_sample_count is None:
            return self.seasonal_lags_steps

        eligible_lags_steps = [
            lag_steps
            for lag_steps in self.seasonal_lags_steps
            if self.training_sample_count - lag_steps - horizon
            >= self.min_samples_per_horizon
        ]

        if eligible_lags_steps:
            return eligible_lags_steps
        raise NotEnoughDataException(
            "Not enough training data for the requested forecast horizon. "
            "Upload more historical data or choose a shorter forecast duration."
        )

    @staticmethod
    def _lags_for_horizon(
        horizon: int,
        max_forecast_horizon: int,
        seasonal_lag_steps: int,
    ) -> list[int]:
        """Build Darts target lags for a forecasting horizon.

        For a forecast target at horizon ``h`` and a seasonal period ``s``, the aligned seasonal reference point is:

            (t + h) - s

        expressed relative to prediction origin ``t``.

        The corresponding aligned Darts lag ``l`` is therefore:

            l = -(s - (h % s))

        where the modulo wraps the horizon within the seasonal cycle.

        Returned lags
        -------------
        The returned lag list always contains:

        - ``l``:
            the lag corresponding to the aligned seasonal position

        In most cases, it additionally contains:

        - ``l - 1``:
            the observation immediately preceding the aligned seasonal position

        Including both lags helps the model capture short-term local dynamics around the seasonal reference point,
        rather than relying on a single aligned observation.

        Example
        -------

        .. mermaid::

            timeline
                title Seasonal alignment example for h=3 and s=24

                section  Model lags
                    t-25
                    t-24 : seasonal anchor for s=24
                    t-23
                    t-22 : preceding point (second Darts lag)
                section Δ24h seasonal offset
                    t-21 : aligned seasonal point for t+3 (first Darts lag)
                    ... t+l ...
                    t-1
                    t : prediction origin (belief time)
                    t+1
                    t+2
                section Forecast horizons
                    t+3 : forecast target at h=3 (event start)
                    t+4
                    ... t+H : max forecast horizon

        For:

            horizon = 3
            seasonal_lag_steps = 24

        we obtain:

            l = -(24 - (3 % 24))
              = -21

        yielding:

            [-21, -22]

        corresponding to:

            t-21 : aligned seasonal position for target t+3
            t-22 : observation immediately preceding it

        Edge case near maximum forecast horizon
        ---------------------------------------
        For horizons near the maximum forecast horizon, only ``l`` is returned.

        This avoids generating additional lag references that are not guaranteed to exist consistently during recursive multi-horizon prediction.
        """

        offset = horizon % seasonal_lag_steps
        aligned_darts_lag = -(seasonal_lag_steps - offset)

        # The preceding lag is omitted for the final forecast horizon,
        # because it is not guaranteed to exist consistently during recursive inference.
        if horizon != max_forecast_horizon - 1:
            darts_lags = [aligned_darts_lag, aligned_darts_lag - 1]
        else:
            darts_lags = [aligned_darts_lag]

        return darts_lags

    def _setup(self) -> None:
        # Imported here rather than at module level to reduce module import time: darts.models.LightGBMModel pulls in lightgbm, which pulls in sklearn and scipy.sparse.
        from darts.models import LightGBMModel

        for horizon in range(self.max_forecast_horizon):
            model_params = self.models_params.copy()
            model_params["output_chunk_shift"] = (
                horizon  # Shift the output by i hours of each sub-model
            )

            # Lag features are dynamically set based on the forecast horizon.
            # todo: include a list of seasonal lags as pd.timedelta objects
            eligible_seasonal_lags_steps = self._filter_eligible_lags_for_horizon(
                horizon
            )
            darts_lags = sorted(
                {
                    darts_lag
                    for seasonal_lag_steps in eligible_seasonal_lags_steps
                    for darts_lag in self._lags_for_horizon(
                        horizon, self.max_forecast_horizon, seasonal_lag_steps
                    )
                }
            )

            # lags = list(range(-1, -25, -1))  # todo: consider letting the model figure out which lags are important
            model_params["lags"] = darts_lags
            if self.use_past_covariates:
                model_params["lags_past_covariates"] = darts_lags

            # The one future covariate lag that is probably the most important is the one at the `horizon`,
            # but here we pass all future lags up until `max_horizon`, and let the model figure it out.
            # One future covariate that is of considerable importance is the cyclic time encoder, which contains information about the time at the `horizon`,
            # i.e. the time of the event that we forecast, rather than the time at which the forecast is made, which would be at lag `0`.

            model_params["lags_future_covariates"] = darts_lags + [0]

            model = LightGBMModel(**model_params)
            self.models.append(model)
