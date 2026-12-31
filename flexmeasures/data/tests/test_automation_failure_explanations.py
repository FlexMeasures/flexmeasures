"""Test that the errors which runs record are explained to users, going by the errors that FlexMeasures really raises."""

from __future__ import annotations

from types import SimpleNamespace

import pandas as pd
import pytest

from flexmeasures.data.automations import RunsRefused
from flexmeasures.data.models.forecasting.exceptions import NotEnoughDataException
from flexmeasures.data.models.planning.exceptions import (
    InfeasibleProblemException,
    UnknownPricesException,
)
from flexmeasures.data.services.automation_failure_explanations import (
    explain_failure,
)
from flexmeasures.data.services.platform_failures import name_error_type


def _explain(error: Exception):
    return explain_failure(
        SimpleNamespace(
            last_error_type=name_error_type(type(error)), last_error_message=str(error)
        )
    )


def test_a_sensor_that_misses_data_is_named(db):
    """The pipeline's own error is explained, whichever role the sensor has in the forecast."""
    from flexmeasures.data.models.forecasting.pipelines.base import BasePipeline

    pipeline = object.__new__(BasePipeline)
    pipeline.missing_threshold = 0.5
    start = pd.Timestamp("2026-08-05T00:00", tz="UTC")
    column = "irradiance (ID: 7)_FR"
    with pytest.raises(NotEnoughDataException) as exc_info:
        pipeline.detect_and_fill_missing_values(
            df=pd.DataFrame(
                {
                    "event_start": pd.date_range(start, periods=4, freq="1h"),
                    column: [1.0, None, None, None],
                }
            ),
            sensors=[SimpleNamespace(event_resolution=pd.Timedelta(hours=1))],
            sensor_names=[column],
            start=start,
            end=start + pd.Timedelta(hours=3),
        )

    explanation = _explain(exc_info.value)

    assert explanation.problem == (
        "Sensor 7 ('irradiance') misses 75.0% of the values this needs, while at most 50.0% may be missing."
    )


def test_a_price_sensor_without_prices_is_named(db):
    from flexmeasures import Asset, AssetType, Sensor
    from flexmeasures.data.models.planning.utils import ensure_prices_are_not_empty

    with pytest.raises(UnknownPricesException) as exc_info:
        market = Asset(name="market", generic_asset_type=AssetType(name="market"))
        prices = Sensor(name="prices", generic_asset=market)
        prices.id = 1012
        ensure_prices_are_not_empty(pd.DataFrame(), prices)

    assert (
        _explain(exc_info.value).problem
        == "There are no prices on sensor 1012 for the period to plan."
    )


@pytest.mark.parametrize(
    "error, problem",
    [
        (
            NotEnoughDataException("Not enough training data."),
            "There is not enough historical data to forecast this far ahead.",
        ),
        (
            UnknownPricesException("Prices unknown for planning window."),
            "There are no prices for the period to plan.",
        ),
        (
            InfeasibleProblemException("infeasible"),
            "No schedule can meet all the limits that are set for the devices and the site.",
        ),
        (
            RunsRefused(
                "Automation 3 runs as Ann (user 5), who is missing or inactive.", 3
            ),
            "Automation 3 runs as Ann (user 5), who is missing or inactive.",
        ),
    ],
)
def test_errors_that_users_can_act_on_are_explained(error, problem):
    explanation = _explain(error)

    assert explanation.problem == problem
    assert explanation.advice


@pytest.mark.parametrize(
    "permission, plain_words",
    [("read", "may not read"), ("create-children", "may not save data on")],
)
def test_a_missing_permission_is_put_in_plain_words(permission, plain_words):
    refusal = f"Automation 3 runs as Ann (user 5), who does not have '{permission}' permission on sensor 8."

    assert _explain(RunsRefused(refusal, 3)).problem == (
        f"Automation 3 runs as Ann (user 5), who {plain_words} sensor 8."
    )


@pytest.mark.parametrize("public", [True, False])
def test_data_missing_on_a_public_sensor_is_up_to_the_host(
    db, setup_accounts, public: bool
):
    """Only the host can add data to a public sensor, such as one with day-ahead prices."""
    from flexmeasures import Asset, AssetType, Sensor

    asset = Asset(
        name=f"market (public: {public})",
        generic_asset_type=AssetType(name=f"market (public: {public})"),
        owner=None if public else setup_accounts["Prosumer"],
    )
    sensor = Sensor(name="prices", generic_asset=asset)
    db.session.add(sensor)
    db.session.flush()

    for error in (
        UnknownPricesException(
            f"Prices unknown for planning window. (sensor {sensor.id})"
        ),
        NotEnoughDataException(
            f"Sensor prices (ID: {sensor.id})_FR-0 has 80.0% missing values which exceeds the allowed threshold of 50.0%"
        ),
    ):
        assert (_explain(error) is None) == public


def test_other_errors_are_not_explained():
    """An error we do not know is up to the host, until we can tell users what to do about it."""
    assert _explain(ValueError("Prices unknown for planning window.")) is None
    assert (
        explain_failure(SimpleNamespace(last_error_type=None, last_error_message=None))
        is None
    )
