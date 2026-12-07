from datetime import datetime, timedelta
import pytest
import pytz

from flexmeasures.data.models.planning.exceptions import UnknownPricesException
from flexmeasures.data.models.planning.process import ProcessScheduler
from flexmeasures.tests.utils import get_test_sensor

tz = pytz.timezone("Europe/Amsterdam")
start = tz.localize(datetime(2015, 1, 2))
end = tz.localize(datetime(2015, 1, 3))
resolution = timedelta(hours=1)


@pytest.mark.parametrize(
    "process_type, optimal_start",
    [("INFLEXIBLE", datetime(2015, 1, 2, 0)), ("SHIFTABLE", datetime(2015, 1, 2, 8))],
)
def test_process_scheduler(
    setup_planning_test_data,
    add_battery_assets,
    process,
    process_type,
    optimal_start,
    db,
):
    """
    Test scheduling a process of 4kW of power that last 4h using the ProcessScheduler
    without time restrictions.
    """

    # get the sensors from the database
    epex_da = get_test_sensor(db)

    flex_model = {
        "duration": "PT4H",
        "process-type": process_type,
        "power": 4,
    }

    flex_context = {
        "consumption-price": {"sensor": epex_da.id},
    }

    scheduler = ProcessScheduler(
        process,
        start,
        end,
        resolution,
        flex_model=flex_model,
        flex_context=flex_context,
    )
    schedule = scheduler.compute()

    optimal_start = tz.localize(optimal_start)

    mask = (optimal_start <= schedule.index) & (
        schedule.index < optimal_start + timedelta(hours=4)
    )

    assert (schedule[mask] == 4).all()
    assert (schedule[~mask] == 0).all()


@pytest.mark.parametrize(
    "process_type, optimal_start",
    [("INFLEXIBLE", datetime(2015, 1, 2, 0)), ("SHIFTABLE", datetime(2015, 1, 2, 8))],
)
def test_duration_exceeds_planning_window(
    add_battery_assets, process, process_type, optimal_start, db
):
    """
    Test scheduling a process that last longer than the planning window.
    """

    # get the sensors from the database
    epex_da = get_test_sensor(db)

    flex_model = {
        "duration": "PT48H",
        "process-type": process_type,
        "power": 4,
    }

    flex_context = {
        "consumption-price": {"sensor": epex_da.id},
    }

    scheduler = ProcessScheduler(
        process,
        start,
        end,
        resolution,
        flex_model=flex_model,
        flex_context=flex_context,
    )
    schedule = scheduler.compute()

    optimal_start = tz.localize(optimal_start)

    assert (schedule == 4).all()


def test_process_scheduler_time_restrictions(
    add_battery_assets, add_market_prices, process, db
):
    """
    Test ProcessScheduler with a time restrictions consisting of a block of 2h starting
    at 8am. The resulting schedules avoid the 8am-10am period and schedules for a valid period.
    """

    # get the sensors from the database
    epex_da = get_test_sensor(db)

    # time parameters

    flex_model = {
        "duration": "PT4H",
        "process-type": "SHIFTABLE",
        "power": 4,
        "time-restrictions": [
            {"start": "2015-01-02T08:00:00+01:00", "duration": "PT2H"}
        ],
    }
    flex_context = {
        "consumption-price": {"sensor": epex_da.id},
    }

    scheduler = ProcessScheduler(
        process,
        start,
        end,
        resolution,
        flex_model=flex_model,
        flex_context=flex_context,
    )
    schedule = scheduler.compute()

    optimal_start = tz.localize(datetime(2015, 1, 2, 10))

    mask = (optimal_start <= schedule.index) & (
        schedule.index < optimal_start + timedelta(hours=4)
    )

    assert (schedule[mask] == 4).all()
    assert (schedule[~mask] == 0).all()

    # check that the time restrictions are fulfilled
    time_restrictions = scheduler.flex_model["time_restrictions"]
    time_restrictions = time_restrictions.tz_convert(tz)

    assert (schedule[time_restrictions] == 0).all()


def test_breakable_scheduler_time_restrictions(
    setup_planning_test_data, add_battery_assets, process, db
):
    """
    Test BREAKABLE process_type of ProcessScheduler by introducing four 1-hour restrictions
    interspaced by 1 hour. The equivalent mask would be the following: [0,...,0,1,0,1,0,1,0,1,0, ...,0].
    Trying to get the best prices (between 9am and 4pm), his makes the schedule choose time periods between
    the time restrictions.
    """

    # get the sensors from the database
    epex_da = get_test_sensor(db)

    # time parameters

    flex_model = {
        "duration": "PT4H",
        "process-type": "BREAKABLE",
        "power": 4,
        "time-restrictions": [
            {"start": "2015-01-02T09:00:00+01:00", "duration": "PT1H"},
            {"start": "2015-01-02T11:00:00+01:00", "duration": "PT1H"},
            {"start": "2015-01-02T13:00:00+01:00", "duration": "PT1H"},
            {"start": "2015-01-02T15:00:00+01:00", "duration": "PT1H"},
        ],
    }

    flex_context = {
        "consumption-price": {"sensor": epex_da.id},
    }

    scheduler = ProcessScheduler(
        process,
        start,
        end,
        resolution,
        flex_model=flex_model,
        flex_context=flex_context,
    )
    schedule = scheduler.compute()

    expected_schedule = [0] * 8 + [4, 0, 4, 0, 4, 0, 4, 0] + [0] * 8

    assert (schedule == expected_schedule).all()

    # check that the time restrictions are fulfilled
    time_restrictions = scheduler.flex_model["time_restrictions"]
    time_restrictions = time_restrictions.tz_convert(tz)

    assert (schedule[time_restrictions] == 0).all()


@pytest.mark.parametrize(
    "process_type, time_restrictions",
    [
        ("BREAKABLE", [{"start": "2015-01-02T00:00:00+01:00", "duration": "PT24H"}]),
        ("INFLEXIBLE", [{"start": "2015-01-02T03:00:00+01:00", "duration": "PT21H"}]),
        ("SHIFTABLE", [{"start": "2015-01-02T03:00:00+01:00", "duration": "PT21H"}]),
    ],
)
def test_impossible_schedules(
    add_battery_assets, process, process_type, time_restrictions, db
):
    """
    Test schedules with time restrictions that make a 4h block not fit anytime during the
    planned window.
    """

    # get the sensors from the database
    epex_da = get_test_sensor(db)

    flex_model = {
        "duration": "PT4H",
        "process-type": process_type,
        "power": 4,
        "time-restrictions": time_restrictions,
    }
    flex_context = {
        "consumption-price": {"sensor": epex_da.id},
    }

    scheduler = ProcessScheduler(
        process,
        start,
        end,
        resolution,
        flex_model=flex_model,
        flex_context=flex_context,
    )

    with pytest.raises(ValueError):
        scheduler.compute()


# A day for which the test price sensor holds no data
start_without_prices = tz.localize(datetime(2020, 6, 1))
end_without_prices = tz.localize(datetime(2020, 6, 2))


@pytest.mark.parametrize("process_type", ["SHIFTABLE", "BREAKABLE"])
def test_process_without_prices_names_the_price_sensor(
    add_battery_assets, process, process_type, db
):
    """Without prices, a process that ranks by cost refuses, naming the sensor.

    SHIFTABLE used to fail inside pandas ("argmin of an empty sequence"),
    BREAKABLE to return an all-zero schedule as if it had been computed.
    """
    epex_da = get_test_sensor(db)

    scheduler = ProcessScheduler(
        process,
        start_without_prices,
        end_without_prices,
        resolution,
        flex_model={"duration": "PT4H", "process-type": process_type, "power": 4},
        flex_context={"consumption-price": {"sensor": epex_da.id}},
    )

    with pytest.raises(UnknownPricesException, match=f"sensor {epex_da.id}"):
        scheduler.compute()


@pytest.mark.parametrize("process_type", ["SHIFTABLE", "BREAKABLE"])
def test_process_filling_the_window_without_prices(
    add_battery_assets, process, process_type, db
):
    """A process at least as long as the window fills all of it, so it needs no prices to be placed."""
    epex_da = get_test_sensor(db)

    scheduler = ProcessScheduler(
        process,
        start_without_prices,
        end_without_prices,
        resolution,
        flex_model={"duration": "PT30H", "process-type": process_type, "power": 4},
        flex_context={"consumption-price": {"sensor": epex_da.id}},
    )
    schedule = scheduler.compute()

    assert (schedule == 4).all()


def test_inflexible_process_without_prices(add_battery_assets, process, db):
    """An INFLEXIBLE process never reads prices, so it is scheduled without them."""
    epex_da = get_test_sensor(db)

    scheduler = ProcessScheduler(
        process,
        start_without_prices,
        end_without_prices,
        resolution,
        flex_model={"duration": "PT4H", "process-type": "INFLEXIBLE", "power": 4},
        flex_context={"consumption-price": {"sensor": epex_da.id}},
    )
    schedule = scheduler.compute()

    assert (schedule.iloc[:4] == 4).all()
    assert (schedule.iloc[4:] == 0).all()


def test_shiftable_process_with_no_fully_priced_block(add_battery_assets, process, db):
    """With a gap in the prices every third hour, no 4-hour block is fully priced.

    The schedule used to stay at zero silently; now the scheduler says why.
    """
    prices_with_gaps = [
        {
            "start": (start + timedelta(hours=h)).isoformat(),
            "duration": "PT2H",
            "value": "10 EUR/MWh",
        }
        for h in range(0, 24, 3)
    ]
    scheduler = ProcessScheduler(
        process,
        start,
        end,
        resolution,
        flex_model={"duration": "PT4H", "process-type": "SHIFTABLE", "power": 4},
        flex_context={"consumption-price": prices_with_gaps},
    )

    with pytest.raises(ValueError, match="No block of 4:00:00 is fully priced"):
        scheduler.compute()


def test_breakable_process_with_too_few_priced_periods(add_battery_assets, process, db):
    """Prices for only the first and last hour cannot place a 4-hour process.

    Unpriced periods used to be filled once the priced ones ran out.
    """
    scattered_prices = [
        {"start": start.isoformat(), "duration": "PT1H", "value": "10 EUR/MWh"},
        {
            "start": (start + timedelta(hours=23)).isoformat(),
            "duration": "PT1H",
            "value": "10 EUR/MWh",
        },
    ]
    scheduler = ProcessScheduler(
        process,
        start,
        end,
        resolution,
        flex_model={"duration": "PT4H", "process-type": "BREAKABLE", "power": 4},
        flex_context={"consumption-price": scattered_prices},
    )

    with pytest.raises(ValueError, match="Only 2 of the 4 periods"):
        scheduler.compute()


def test_process_with_a_fixed_price(add_battery_assets, process, db):
    """A fixed price is accepted, as it is for storage; with no price to beat, the block starts first thing."""
    scheduler = ProcessScheduler(
        process,
        start,
        end,
        resolution,
        flex_model={"duration": "PT4H", "process-type": "SHIFTABLE", "power": 4},
        flex_context={"consumption-price": "100 EUR/MWh"},
    )
    schedule = scheduler.compute()

    assert (schedule.iloc[:4] == 4).all()
    assert (schedule.iloc[4:] == 0).all()
