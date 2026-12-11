import pytest

from datetime import datetime, timedelta
from pytz import timezone

from sqlalchemy import select

from flexmeasures.data.models.reporting.profit import ProfitOrLossReporter
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.tests.utils import get_test_sensor


@pytest.mark.parametrize(
    "use_power_sensor, loss_is_positive",
    [(False, False), (True, False), (False, True), (True, True)],
)
def test_profit_reporter(app, db, profit_report, use_power_sensor, loss_is_positive):
    (
        profit_sensor_hourly,
        profit_sensor_daily,
        power_sensor,
        energy_sensor,
    ) = profit_report
    output_sensor = energy_sensor

    if use_power_sensor:
        output_sensor = power_sensor

    epex_da = get_test_sensor(db)
    epex_da_production = db.session.execute(
        select(Sensor).filter(Sensor.name == "epex_da_production")
    ).scalar_one_or_none()

    profit_reporter = ProfitOrLossReporter(
        consumption_price_sensor=epex_da,
        production_price_sensor=epex_da_production,
        loss_is_positive=loss_is_positive,
    )

    sign = 1.0

    if loss_is_positive:
        sign = -1.0

    tz = timezone("Europe/Amsterdam")

    result = profit_reporter.compute(
        start=tz.localize(datetime(2015, 1, 3)),
        end=tz.localize(datetime(2015, 1, 4)),
        input=[dict(sensor=output_sensor)],
        output=[
            dict(sensor=profit_sensor_hourly),
            dict(sensor=profit_sensor_daily),
        ],
    )

    result_hourly = result[0]["data"]
    result_daily = result[1]["data"]

    assert result_hourly.event_resolution == timedelta(hours=1)

    # period of negative prices

    # in the period from 00:00 to 03:00
    # the device produces 100kWh hourly at a -50 EUR/MWh price
    assert (result_hourly[0:4] == -5 * sign).event_value.all()

    # in the period from 04:00 to 08:00
    # the device consumes 100kWh hourly at a 10 EUR/MWh price
    assert (result_hourly[4:8] == 1 * sign).event_value.all()

    # period of positive prices

    # in the period from 08:00 to 12:00
    # the device produces 100kWh hourly at a 60 EUR/MWh price
    assert (result_hourly[8:12] == 6 * sign).event_value.all()

    # in the period from 12:00 to 16:00
    # the device produces 100kWh hourly at a 100 EUR/MWh price
    assert (result_hourly[12:16] == -10 * sign).event_value.all()

    assert result_daily.event_value.iloc[0] == result_hourly.sum().iloc[0]


def test_profit_reporter_without_prices_reports_no_value(app, db, profit_report):
    """A day without prices has no profit, rather than a profit of 0."""
    _, profit_sensor_daily, power_sensor, _ = profit_report
    epex_da = get_test_sensor(db)
    price_sensor = Sensor(
        "price without data",
        generic_asset=epex_da.generic_asset,
        event_resolution=epex_da.event_resolution,
        unit=epex_da.unit,
        timezone=epex_da.timezone,
    )
    db.session.add(price_sensor)
    db.session.flush()
    tz = timezone("Europe/Amsterdam")

    result = ProfitOrLossReporter(
        consumption_price_sensor=price_sensor,
        production_price_sensor=price_sensor,
    ).compute(
        start=tz.localize(datetime(2015, 1, 3)),
        end=tz.localize(datetime(2015, 1, 4)),
        input=[dict(sensor=power_sensor)],
        output=[dict(sensor=profit_sensor_daily)],
    )

    assert len(result[0]["data"]) > 0  # a row was computed, so this is not vacuous
    assert result[0]["data"].event_value.isna().all()
