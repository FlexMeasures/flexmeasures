"""Tests for the per-slot reaction rules (FlexMeasures issue #2894).

When a flex-model device sets ``react`` (and ``return_multiple`` is True),
the scheduler also returns, for that device, a ``"reaction_rule"`` entry with per-slot values:
``p``, the planned power; ``reference``, the uncontrolled power the plan is balanced against;
``curve``, the device's setpoint for each deviation ``m_uncontrolled - reference``, with ``m_uncontrolled`` the measured uncontrolled power at the connection;
and the deprecated ``react`` and ``band``, the latter a list of (min, max) power ranges the device may move within.
Where a test speaks of a device's headroom, it means the deviations around zero its curve lets pass, where the curve is flat at the plan.

The reaction directions, the reaction time and the retrigger flag are not yet exposed through the public schemas;
the tests set their internal keys on the deserialized flex config.
"""

from datetime import timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.planning.storage import StorageScheduler
from flexmeasures.data.models.planning.utils import evaluate_curve, initialize_index
from flexmeasures.data.models.time_series import Sensor, TimedBelief
from flexmeasures.data.services.utils import get_or_create_model

# The rules derive from the plan, so they must hold under each solver backend.
RUN_UNDER_EACH_SOLVER = True

START = pd.Timestamp("2026-01-01T00:00:00+01:00")
RESOLUTION = timedelta(hours=1)
TOLERANCE = 1e-6  # MW


def _build_site(
    db,
    site_name: str,
    consumption_prices: list[float] | str,
    production_prices: list[float] | str,
    load_kw: float | list[float] | None,
    n_hours: int = 4,
    resolution: timedelta = RESOLUTION,
):
    """Build a site with a battery power sensor and (optionally) an uncontrolled load.

    Returns (site, battery_power_sensor, load_sensor_or_None, price_fields, end).
    The load sensor is listed under ``inflexible-consumption``, so it stores consumption as positive values,
    i.e. ``load_kw`` > 0 means the site consumes ``load_kw`` kW (and < 0 means it produces), per slot when given as a list.
    A site built before (by the same test under another solver backend) is returned as is.
    With another ``resolution`` than an hour, ``n_hours`` counts its slots, and so do ``load_kw`` and the prices when given as lists.
    """
    end = START + n_hours * resolution
    site = db.session.query(GenericAsset).filter_by(name=site_name).one_or_none()
    if site is not None:
        sensors = {sensor.name: sensor for sensor in site.sensors}
        price_fields = {
            field: (
                prices
                if isinstance(prices, str)
                else {"sensor": sensors[f"{field} {site_name}"].id}
            )
            for field, prices in (
                ("consumption-price", consumption_prices),
                ("production-price", production_prices),
            )
        }
        return site, sensors["battery power"], sensors.get("load"), price_fields, end

    site_type = get_or_create_model(GenericAssetType, name="reaction test site")
    site = GenericAsset(name=site_name, generic_asset_type=site_type)
    db.session.add(site)
    db.session.flush()

    index = initialize_index(START, end, resolution)
    source = get_or_create_model(
        DataSource, name="reaction test source", type="forecaster"
    )

    battery_power = Sensor(
        name="battery power", generic_asset=site, unit="MW", event_resolution=resolution
    )
    db.session.add(battery_power)

    load_sensor = None
    if load_kw is not None:
        loads = load_kw if isinstance(load_kw, list) else [load_kw] * n_hours
        load_sensor = Sensor(
            name="load", generic_asset=site, unit="MW", event_resolution=resolution
        )
        db.session.add(load_sensor)
        db.session.flush()
        db.session.add_all(
            TimedBelief(
                sensor=load_sensor,
                source=source,
                event_start=dt,
                belief_time=START,
                event_value=load / 1000,
            )
            for dt, load in zip(index, loads)
        )

    price_fields = {}
    for field, prices in (
        ("consumption-price", consumption_prices),
        ("production-price", production_prices),
    ):
        if isinstance(prices, str):
            price_fields[field] = prices
            continue
        price_sensor = Sensor(
            name=f"{field} {site_name}",
            generic_asset=site,
            unit="EUR/MWh",
            event_resolution=resolution,
        )
        db.session.add(price_sensor)
        db.session.flush()
        db.session.add_all(
            TimedBelief(
                sensor=price_sensor,
                source=source,
                event_start=dt,
                belief_time=START,
                event_value=price,
            )
            for dt, price in zip(index, prices)
        )
        price_fields[field] = {"sensor": price_sensor.id}

    db.session.commit()
    return site, battery_power, load_sensor, price_fields, end


def _battery_flex_model(sensor: Sensor, react: bool = True, **extra) -> dict:
    return {
        "sensor": sensor.id,
        "power-capacity": "10 kW",
        "soc-at-start": "0.005 MWh",
        "soc-min": "0 MWh",
        "soc-max": "0.02 MWh",
        "react": react,
        **extra,
    }


def _compute_reaction(
    site,
    battery_power,
    load_sensor,
    price_fields,
    end,
    site_power_capacity: str | None,
    flex_model: list[dict] | None = None,
    flex_context_extra: dict | None = None,
    internal_device_keys: dict[int, dict] | None = None,
    internal_context_keys: dict | None = None,
    start: pd.Timestamp = START,
    resolution: timedelta = RESOLUTION,
) -> dict[int, pd.DataFrame]:
    """Schedule the site and return each device's reaction rule data by sensor ID.

    ``start`` moves the start of the schedule (and its belief time), for a re-schedule later on.
    ``flex_context_extra`` adds public flex-context fields.
    A ``site_power_capacity`` of None leaves the site without one.
    ``internal_device_keys`` (by device index) and ``internal_context_keys`` are set on the deserialized flex config,
    the way the scheduler reads keys the public schemas do not expose yet.
    """
    if flex_model is None:
        flex_model = [_battery_flex_model(battery_power)]
    flex_context = {
        **price_fields,
        **(
            {"site-power-capacity": site_power_capacity}
            if site_power_capacity is not None
            else {}
        ),
        **(flex_context_extra or {}),
    }
    if load_sensor is not None:
        flex_context["inflexible-consumption"] = [{"sensor": load_sensor.id}]

    scheduler = StorageScheduler(
        asset_or_sensor=site,
        start=start,
        end=end,
        resolution=resolution,
        belief_time=start,
        flex_model=flex_model,
        flex_context=flex_context,
        return_multiple=True,
    )
    scheduler.deserialize_config()
    for d, keys in (internal_device_keys or {}).items():
        scheduler.flex_model[d].update(keys)
    scheduler.flex_context.update(internal_context_keys or {})
    results = scheduler.compute()
    rules = [r for r in results if r["name"] == "reaction_rule"]
    assert len(rules) == sum(1 for fm in flex_model if fm.get("react"))
    return {rule["sensor"].id: rule for rule in rules}


def _clip_to_band(
    value: float, band: list[tuple[float, float]], current: float | None = None
) -> float:
    """The client rule for a band of several ranges: a value inside a range is returned as is,
    a value beyond the band's ends is clipped to the nearest end,
    and a value in a hole between two ranges is rounded to the edge on the side of the device's current mode,
    which is the range holding ``current`` (the plan, at the start of a slot).
    """
    if any(lo <= value <= hi for lo, hi in band):
        return value
    if value < band[0][0]:
        return band[0][0]
    if value > band[-1][1]:
        return band[-1][1]
    current = value if current is None else current
    for (_, previous_hi), (next_lo, _) in zip(band, band[1:]):
        if previous_hi < value < next_lo:
            return previous_hi if current <= previous_hi else next_lo
    raise AssertionError("a value is either in a range, beyond an end, or in a hole")


def _react(row: pd.Series, deviation: float) -> float:
    """The setpoint the device's response curve gives for a deviation, as a client evaluates it; the plan where the device has no curve."""
    if row["curve"] is None:
        return row["p"]
    return evaluate_curve(list(zip(*row["curve"])), deviation, plan=row["p"])


def _assert_bands_are_well_formed(data: pd.DataFrame):
    """Every band is a sorted list of disjoint finite ranges, one of which holds the planned power."""
    for _, row in data.iterrows():
        band = row["band"]
        assert len(band) >= 1
        previous_hi = -np.inf
        for lo, hi in band:
            assert np.isfinite(lo) and np.isfinite(
                hi
            ), "a power-capacity bounds every side"
            assert lo <= hi
            assert lo > previous_hi
            previous_hi = hi
        assert np.isclose(
            _clip_to_band(row["p"], band, row["p"]), row["p"], atol=TOLERANCE
        )
        if row["react"] == 0:
            assert band == [(row["p"], row["p"])]


def test_reaction_band_reference_and_react_hand_verified(app, db):
    """Battery + uncontrolled load: hand-verified band, reference and react share per slot.

    Setup (all powers in kW, consumption positive; 4 hourly slots):

    - battery: power capacity 10, soc-at-start 5 kWh, soc-min 0, soc-max 20 kWh;
    - constant uncontrolled load of 8;
    - site power capacity 15 (so the battery can charge at most 7);
    - prices (both directions, so symmetric): [10, 50, 10, 45] EUR/MWh.

    The optimal plan is p = [7, -10, 7, -9]:
    charge at max in cheap hours (limited by the site fuse) and discharge at max in expensive hours, ending empty.

    Hand-derived reaction values:

    - reference: the uncontrolled load, [8, 8, 8, 8], without the battery's own plan;
    - react: the site capacity binds at the optimum in slots 0 and 2 (net flow exactly 15, the capacity kink), so the battery gets 1 there;
      in slots 1 and 3, the symmetric prices make no price kink, but the site capacity (±15) lies on both sides of the plan, so the battery gets 1 there too;
    - headroom: 0 on both sides at the capacity kink (slots 0 and 2);
      in slots 1 and 3, the distances from the connection power (-2 and -1) to the site's export and import limits, so [-13, 17] and [-14, 16];
    - band, from the device's own limits only (the site headroom does not narrow it):
      the device cap (±10) and the stock reachability given the planned SoC at the start of the slot (5, 12, 2 and 9 kWh),
      so slot 0 gets [-5, 10], slot 1 [-10, 8], slot 2 [-2, 10] and slot 3 [-9, 10].
    """
    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Reaction site (hand-verified)",
        consumption_prices=[10, 50, 10, 45],
        production_prices=[10, 50, 10, 45],
        load_kw=8,
    )
    data = _compute_reaction(
        site, battery_power, load_sensor, price_fields, end, site_power_capacity="15 kW"
    )[battery_power.id]["data"]

    np.testing.assert_allclose(
        data["p"], [0.007, -0.010, 0.007, -0.009], atol=TOLERANCE, err_msg="plan"
    )
    np.testing.assert_allclose(
        data["reference"], [0.008, 0.008, 0.008, 0.008], atol=TOLERANCE, err_msg="L̂"
    )
    np.testing.assert_allclose(data["react"], [1, 1, 1, 1], err_msg="react")
    bands = data["band"].tolist()
    np.testing.assert_allclose(bands[0], [(-0.005, 0.010)], atol=TOLERANCE)
    np.testing.assert_allclose(bands[2], [(-0.002, 0.010)], atol=TOLERANCE)
    np.testing.assert_allclose(bands[1], [(-0.010, 0.008)], atol=TOLERANCE)
    np.testing.assert_allclose(bands[3], [(-0.009, 0.010)], atol=TOLERANCE)


@pytest.mark.parametrize("load_kw", [8, None])
def test_house_as_forecast_keeps_the_plan(app, db, load_kw):
    """When the connection behaves as forecast, every setpoint equals the plan, whatever the react share.

    That holds when the reference is the uncontrolled forecast (so the deviation from the balance point is zero) and the band contains the plan.
    Without any uncontrolled device, the reference is 0, not null.
    """
    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name=f"Reaction site (as forecast, load {load_kw})",
        consumption_prices=[10, 50, 10, 45],
        production_prices=[10, 50, 10, 45],
        load_kw=load_kw,
    )
    data = _compute_reaction(
        site, battery_power, load_sensor, price_fields, end, site_power_capacity="15 kW"
    )[battery_power.id]["data"]

    _assert_bands_are_well_formed(data)
    uncontrolled = 0.008 if load_kw else 0.0
    np.testing.assert_allclose(data["reference"], uncontrolled, atol=TOLERANCE)
    for _, row in data.iterrows():
        measured_uncontrolled = row["reference"]  # the house behaves as forecast
        for react in (0, 1):
            setpoint = _clip_to_band(
                row["p"] - react * (measured_uncontrolled - row["reference"]),
                row["band"],
                row["p"],
            )
            assert setpoint == row["p"]


def test_react_classes_on_a_mixed_day(app, db, no_value_after_the_schedule):
    """The react share is classified per slot, following the rules of the reaction rules.

    Four hourly slots (prices in EUR/MWh as consumption/production, powers in kW):

    - slot 0, cheap night (30/30, nothing uncontrolled): the battery charges 4 kW to cover the evening, with no price kink,
      but the site capacity lies 11 kW above and 19 kW below that import, so react 1, with those distances as headroom;
    - slot 1, sunny midday (50/5, 6 kW of PV): the battery absorbs all PV, so the planned connection power is zero
      while the production price is below the consumption price, so react 1;
    - slot 2, expensive evening (100/100, nothing uncontrolled): the battery discharges its full 10 kW, with no price kink,
      and the site capacity lies 5 kW beyond that export and 25 kW above it, so react 1, with those distances as headroom;
    - slot 3, fuse-binding (20/20, 20 kW of load): the battery must discharge 5 kW to keep the connection at 15 kW, so react 1.
    """
    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Reaction site (mixed day)",
        consumption_prices=[30, 50, 100, 20],
        production_prices=[30, 5, 100, 20],
        load_kw=[0, -6, 0, 20],
    )
    data = _compute_reaction(
        site, battery_power, load_sensor, price_fields, end, site_power_capacity="15 kW"
    )[battery_power.id]["data"]

    np.testing.assert_allclose(
        data["p"], [0.004, 0.006, -0.010, -0.005], atol=TOLERANCE, err_msg="plan"
    )
    np.testing.assert_allclose(
        data["reference"], [0, -0.006, 0, 0.020], atol=TOLERANCE, err_msg="L̂"
    )
    np.testing.assert_allclose(data["react"], [1, 1, 1, 1], err_msg="react per slot")
    _assert_bands_are_well_formed(data)


MODES_IDLE_OR_1_4_TO_2_KW = [
    {"consumption-range": ["0 kW", "0 kW"]},
    {"consumption-range": ["1.4 kW", "2 kW"]},
    {"production-range": ["1.4 kW", "2 kW"]},
]


def _mode_battery(sensor: Sensor, **extra) -> dict:
    """A battery that is idle, or charges or discharges between 1.4 and 2 kW, starting empty."""
    return _battery_flex_model(
        sensor,
        **{
            "power-capacity": "2 kW",
            "soc-at-start": "0 MWh",
            "operation-modes": MODES_IDLE_OR_1_4_TO_2_KW,
            **extra,
        },
    )


def test_mode_shaped_plan_is_balanced_at_its_miss(app, db, no_value_after_the_schedule):
    """A plan that operation modes keep 0.2 kW off zero still reacts, against the balance point rather than the forecast.

    Two hourly slots. In the first, 1.2 kW of surplus sun meets a feed-in price (5) below the import price (50):
    the battery charges its smallest step of 1.4 kW to store the sun for the second slot,
    where a 1.4 kW load at an import price of 100 is served from the battery.
    The planned connection power in the first slot is +0.2 kW, within the 1.4 kW gap between idle and the charging range,
    so the slot is held at zero: the reference is -1.4 kW (the negative of the plan), react is 1,
    and the band lists idle and the charging range [1.4, 2] kW.
    A mode-shaped miss is on the kink, so its headroom is 0 on both sides, around the balance point the reference stands for:
    the house as forecast is a deviation of 0.2 kW from it, all of which the device takes.
    Applying the client rule, 0.3 kW of extra sun gives a setpoint of 1.5 kW,
    and the house as forecast gives a raw value of 1.2 kW in the hole, rounded to the plan's side: exactly the plan.
    In the second slot the battery empties itself, so its discharging range is a point, but idling or charging stay feasible,
    so it still reacts, against the forecast (the plan sits on the balancing power).
    """
    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Reaction site (mode-shaped plan)",
        consumption_prices=[50, 100],
        production_prices=[5, 5],
        load_kw=[-1.2, 1.4],
        n_hours=2,
    )
    data = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="100 kW",
        flex_model=[_mode_battery(battery_power)],
    )[battery_power.id]["data"]

    np.testing.assert_allclose(
        data["p"], [0.0014, -0.0014], atol=TOLERANCE, err_msg="plan"
    )
    np.testing.assert_allclose(data["react"], [1, 1], err_msg="react")
    np.testing.assert_allclose(
        data["reference"], [-0.0014, 0.0014], atol=TOLERANCE, err_msg="balance point"
    )
    np.testing.assert_allclose(
        data["band"].iloc[0], [(0, 0), (0.0014, 0.002)], atol=TOLERANCE
    )
    np.testing.assert_allclose(
        data["band"].iloc[1],
        [(-0.0014, -0.0014), (0, 0), (0.0014, 0.002)],
        atol=TOLERANCE,
    )

    row = data.iloc[0]
    p, reference = row["p"], row["reference"]
    house_as_forecast = -0.0012
    assert _react(row, house_as_forecast - reference) == p
    extra_sun = -0.0015
    assert _react(row, extra_sun - reference) == pytest.approx(0.0015, abs=TOLERANCE)


def test_miss_beyond_the_dead_zone_is_not_classified(app, db):
    """A device at its capacity while the house still exports misses the price kink not because of its modes, so it reacts against the forecast.

    With 5 kW of surplus sun, the battery charges its full 2 kW to serve the second slot's load,
    leaving 3 kW of export: balancing the connection would take 5 kW, beyond the device's 2 kW range, not in a hole between its modes,
    so the reference is the forecast.
    A rise of the load within the 3 kW up to the price kink leaves it charging 2 kW.
    A rise beyond it does too: the stored energy serves the second slot's load at 100, worth more than importing it now at 50.
    """
    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Reaction site (miss beyond the dead zone)",
        consumption_prices=[50, 100],
        production_prices=[5, 5],
        load_kw=[-5, 2],
        n_hours=2,
    )
    data = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="100 kW",
        flex_model=[_mode_battery(battery_power)],
    )[battery_power.id]["data"]
    np.testing.assert_allclose(data["p"].iloc[0], 0.002, atol=TOLERANCE, err_msg="plan")
    assert data["react"].iloc[0] == 1
    np.testing.assert_allclose(
        data["reference"].iloc[0], -0.005, atol=TOLERANCE, err_msg="forecast"
    )
    np.testing.assert_allclose(
        data["band"].iloc[0], [(0, 0), (0.0014, 0.002)], atol=TOLERANCE
    )
    row = data.iloc[0]
    assert _react(row, 0.002) == pytest.approx(0.002, abs=TOLERANCE), "within"
    assert _react(row, 0.0035) == pytest.approx(0.002, abs=TOLERANCE), "beyond"


def _charger(sensor: Sensor, **extra) -> dict:
    """A charger that is idle or charges between 1.4 and 7.4 kW, starting empty, with room for 30 kWh."""
    return _battery_flex_model(
        sensor,
        **{
            "power-capacity": "7.4 kW",
            "soc-at-start": "0 MWh",
            "soc-max": "0.03 MWh",
            "operation-modes": [
                {"consumption-range": ["0 kW", "0 kW"]},
                {"consumption-range": ["1.4 kW", "7.4 kW"]},
            ],
            **extra,
        },
    )


def test_clouds_where_sun_was_planned_with_a_target_this_evening(app, db):
    """A planned deviation from the balance point keeps the forecast as reference, and the kink within reach gives react 1.

    A charger (idle or 1.4 to 7.4 kW) meets 4.4 kW of surplus sun in each of four hourly slots, with feed-in below import,
    and must hold 21.2 kWh by the evening. Import gets cheaper over the day, so the plan absorbs the sun (4.4 kW) in the first
    two slots and imports the missing 3.6 kWh as late as it can: 5.0 kW in the third slot and the full 7.4 kW in the fourth.
    The balancing power (4.4 kW) lies inside the charging range in every slot, so the plan's misses are deliberate, not mode-shaped,
    and the reference stays the forecast of -4.4 kW. The band lists every feasible range: idle and the charging range at first,
    then only the charging range with its lower bound rising as the (hard) target comes within reach,
    and in the last slot a single point, so the charger does not react there.
    In the third slot, the plan imports 0.6 kW, so of 1 kW of extra sun the charger lets 0.6 kW pass, up to the price kink, and absorbs the rest: the client rule gives 5.4 kW.
    """
    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Reaction site (clouds and a target)",
        consumption_prices=[50, 49, 48, 47],
        production_prices=[5, 5, 5, 5],
        load_kw=[-4.4, -4.4, -4.4, -4.4],
    )
    data = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="100 kW",
        flex_model=[
            _charger(
                battery_power,
                **{
                    "soc-targets": [
                        {"datetime": end.isoformat(), "value": "0.0212 MWh"}
                    ]
                },
            )
        ],
        # A hard target, so that its reachability narrows the band.
        flex_context_extra={"relax-soc-constraints": False},
    )[battery_power.id]["data"]

    np.testing.assert_allclose(
        data["p"], [0.0044, 0.0044, 0.0050, 0.0074], atol=TOLERANCE, err_msg="plan"
    )
    np.testing.assert_allclose(data["react"], [1, 1, 1, 0], err_msg="react")
    np.testing.assert_allclose(
        data["reference"], -0.0044, atol=TOLERANCE, err_msg="forecast"
    )
    expected_bands = [
        [(0, 0), (0.0014, 0.0074)],
        [(0.0020, 0.0074)],
        [(0.0050, 0.0074)],
        [(0.0074, 0.0074)],
    ]
    for band, expected in zip(data["band"], expected_bands):
        np.testing.assert_allclose(band, expected, atol=TOLERANCE)

    row = data.iloc[2]
    p, reference = row["p"], row["reference"]
    extra_sun = -0.0054
    # The third slot imports 0.6 kW, so the charger lets 0.6 kW of extra sun pass and absorbs the rest.
    assert _react(row, extra_sun - reference) == pytest.approx(0.0054, abs=TOLERANCE)
    assert _react(row, -0.0044 - reference) == p
    # A cloud pushes the connection away from the price kink, far from the site capacity: the setpoint stays at the plan.
    cloud = -0.0034
    assert _react(row, cloud - reference) == pytest.approx(0.0050, abs=TOLERANCE)

    # The first slot holds the connection at zero, at the kink, so its band is symmetric:
    # 1 kW of extra sun raises the setpoint to 5.4 kW, and a 1 kW cloud lowers it to 3.4 kW.
    row = data.iloc[0]
    p, reference = row["p"], row["reference"]
    assert _react(row, -0.0054 - reference) == pytest.approx(0.0054, abs=TOLERANCE)
    assert _react(row, -0.0034 - reference) == pytest.approx(0.0034, abs=TOLERANCE)


def test_retrigger_after_absorbing_restores_the_target(app, db):
    """Absorbing a deviation leaves the state of charge short of the plan, and a re-schedule from there still meets the target.

    The charger and site of the test above plan 4.4, 4.4, 5.0 and 7.4 kW towards 21.2 kWh by the evening.
    In the first slot, clouds take 2 kW of the sun: the charger reacts and charges only 2.4 kW, ending the slot 2 kWh short of the plan.
    Nothing in the rules makes up for that energy: following the rest of the plan would miss the target by those 2 kWh.
    Re-scheduled from the second slot with the lower state of charge, the plan meets the target again.
    """
    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Reaction site (retrigger after absorbing)",
        consumption_prices=[50, 49, 48, 47],
        production_prices=[5, 5, 5, 5],
        load_kw=[-4.4, -4.4, -4.4, -4.4],
    )
    target = 0.0212  # MWh
    soc_targets = {
        "soc-targets": [{"datetime": end.isoformat(), "value": f"{target} MWh"}]
    }
    data = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="100 kW",
        flex_model=[_charger(battery_power, **soc_targets)],
        flex_context_extra={"relax-soc-constraints": False},
    )[battery_power.id]["data"]
    np.testing.assert_allclose(
        data["p"], [0.0044, 0.0044, 0.0050, 0.0074], atol=TOLERANCE, err_msg="plan"
    )

    # The first slot, with 2 kW less sun than forecast.
    row = data.iloc[0]
    p, reference = row["p"], row["reference"]
    m_uncontrolled = -0.0024
    setpoint = _react(row, m_uncontrolled - reference)
    assert setpoint == pytest.approx(0.0024, abs=TOLERANCE)
    soc = setpoint * (RESOLUTION / timedelta(hours=1))
    planned_soc = p * (RESOLUTION / timedelta(hours=1))
    assert planned_soc - soc == pytest.approx(0.002, abs=TOLERANCE), "SoC short"
    rest_of_plan = data["p"].iloc[1:].sum() * (RESOLUTION / timedelta(hours=1))
    assert soc + rest_of_plan == pytest.approx(
        target - 0.002, abs=TOLERANCE
    ), "the rest of the plan misses the target by the energy absorbed"

    # The retrigger: a new schedule from the second slot, starting from the state of charge actually reached.
    new_data = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="100 kW",
        flex_model=[
            _charger(battery_power, **{"soc-at-start": f"{soc} MWh", **soc_targets})
        ],
        flex_context_extra={"relax-soc-constraints": False},
        start=START + RESOLUTION,
    )[battery_power.id]["data"]
    assert len(new_data) == 3
    new_energy = new_data["p"].sum() * (RESOLUTION / timedelta(hours=1))
    assert soc + new_energy == pytest.approx(
        target, abs=TOLERANCE
    ), "the re-schedule meets the target"
    _assert_bands_are_well_formed(new_data)


def test_negative_feed_in_without_a_forecast(app, db):
    """Without any uncontrolled device the reference is 0.0, and a negative feed-in price puts the price kink at zero.

    Paid to consume, the charger fills its 4.4 kWh in the first slot (4.4 kW, within its 1.4 to 7.4 kW range) and idles in the second.
    In the first slot the plan imports 4.4 kW, off the kink, so the charger lets extra production pass down to the price kink, 4.4 kW below,
    and the full stock leaves it no room to charge more beyond that;
    a rise of the load is let pass up to the site capacity, 95.6 kW above the plan, and only beyond it would the charger charge less.
    In the second slot its range is a point, so it does not react there.
    """
    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Reaction site (negative feed-in, no forecast)",
        consumption_prices="-10 EUR/MWh",
        production_prices="-10 EUR/MWh",
        load_kw=None,
        n_hours=2,
    )
    data = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="100 kW",
        flex_model=[_charger(battery_power, **{"soc-max": "0.0044 MWh"})],
    )[battery_power.id]["data"]
    np.testing.assert_allclose(data["p"], [0.0044, 0], atol=TOLERANCE, err_msg="plan")
    np.testing.assert_allclose(data["react"], [1, 0], err_msg="react")
    np.testing.assert_allclose(
        data["reference"], [0.0, 0.0], atol=TOLERANCE, err_msg="reference"
    )
    np.testing.assert_allclose(
        data["band"].iloc[0], [(0, 0), (0.0014, 0.0044)], atol=TOLERANCE
    )
    np.testing.assert_allclose(data["band"].iloc[1], [(0, 0)], atol=TOLERANCE)
    _assert_bands_are_well_formed(data)
    row = data.iloc[0]
    assert _react(row, -0.002) == pytest.approx(0.0044, abs=TOLERANCE), "extra sun"
    assert _react(row, 0.05) == pytest.approx(
        0.0044, abs=TOLERANCE
    ), "within the headroom"
    assert _react(row, 0.0966) == pytest.approx(0.0034, abs=TOLERANCE), "beyond"


@pytest.mark.parametrize(
    ["soc_maxima", "expected_react", "expected_band"],
    [
        # Room to charge: idle and the charging range are feasible, and the idle plan reacts against the balance point 0.0.
        (None, 1, [(0, 0), (0.0014, 0.0074)]),
        # A soft soc-maxima that charging would breach within the slot empties the charging range: a one-point band, no reaction.
        ("0.001 MWh", 0, [(0, 0)]),
    ],
)
def test_idle_plan_with_a_surplus(app, db, soc_maxima, expected_react, expected_band):
    """An idle charger facing 1.2 kW of surplus reacts when it has room to charge, against a balance point of 0.0.

    Storing the surplus would take the charger's smallest step of 1.4 kW, importing 0.2 kW at 50 instead of exporting 1.2 kW at 5,
    and the stored energy has no later use, so the plan idles: the balancing power (1.2 kW) falls in the hole between idle and charging,
    with the plan at its lower edge, so the reference is 0.0 rather than the -1.2 kW forecast.
    For the same reason, the curve leaves the charger idle under 0.5 kW of extra sun, and under the house as forecast.
    The soc-maxima is left soft (the default relaxation), yet it narrows the band like a hard limit.
    """
    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name=f"Reaction site (idle plan, soc-maxima {soc_maxima})",
        consumption_prices="50 EUR/MWh",
        production_prices="5 EUR/MWh",
        load_kw=-1.2,
        n_hours=1,
    )
    data = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="100 kW",
        flex_model=[
            _charger(
                battery_power,
                **({} if soc_maxima is None else {"soc-maxima": soc_maxima}),
            )
        ],
    )[battery_power.id]["data"]
    row = data.iloc[0]
    np.testing.assert_allclose(row["p"], 0, atol=TOLERANCE, err_msg="plan")
    assert row["react"] == expected_react
    np.testing.assert_allclose(row["band"], expected_band, atol=TOLERANCE)
    if expected_react:
        np.testing.assert_allclose(row["reference"], 0.0, atol=TOLERANCE)
        extra_sun = -0.0017
        assert _react(row, extra_sun - row["reference"]) == 0
        house_as_forecast = -0.0012
        assert _react(row, house_as_forecast - row["reference"]) == 0
    else:
        np.testing.assert_allclose(row["reference"], -0.0012, atol=TOLERANCE)


def test_plan_just_below_the_fuse_absorbs_what_would_cross_it(app, db):
    """A plan that the modes keep less than a step below the fuse is not at the capacity kink, but the charger absorbs what would cross the fuse, beyond its headroom.

    A one-phase connection of 5.75 kW, 2 kW of surplus sun, feed-in below import, and a charger (idle or 1.4 to 7.4 kW)
    that must hold 13 kWh after two hours. Import is cheaper in the first hour, so the charger takes its full 7.4 kW then
    (importing 5.4 kW, 0.35 kW below the fuse) and the remaining 5.6 kW in the second hour.
    Balancing the connection at the fuse would take 7.75 kW, beyond the charger's reach, but balancing it at zero takes 2 kW:
    the first slot holds the price kink, against the forecast, and its plan imports 5.4 kW, off the kink and at the charger's limit.
    The charger cannot charge more, but the target still lets it give up 1.8 kW, and the fuse is 0.35 kW above the plan:
    the slot reacts with every range the target leaves feasible, with a headroom of 5.4 kW below (to the price kink) and 0.35 kW above (to the fuse),
    so 0.5 kW less sun than forecast lowers the setpoint by the 0.15 kW beyond the headroom, to 7.25 kW, holding the connection at the fuse instead of blowing it,
    and 0.3 kW less sun stays within the headroom and leaves the plan alone.
    The second slot's range is pinned by the target, so it does not react.
    """
    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Reaction site (just below the fuse)",
        consumption_prices=[49, 50],
        production_prices=[5, 5],
        load_kw=[-2, -2],
        n_hours=2,
    )
    data = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="5.75 kW",
        flex_model=[
            _charger(
                battery_power,
                **{
                    "soc-targets": [{"datetime": end.isoformat(), "value": "0.013 MWh"}]
                },
            )
        ],
        flex_context_extra={"relax-soc-constraints": False},
    )[battery_power.id]["data"]
    np.testing.assert_allclose(
        data["p"], [0.0074, 0.0056], atol=TOLERANCE, err_msg="plan"
    )
    np.testing.assert_allclose(data["react"], [1, 0], err_msg="react")
    np.testing.assert_allclose(
        data["reference"], -0.002, atol=TOLERANCE, err_msg="forecast"
    )
    np.testing.assert_allclose(data["band"].iloc[0], [(0.0056, 0.0074)], atol=TOLERANCE)
    np.testing.assert_allclose(data["band"].iloc[1], [(0.0056, 0.0056)], atol=TOLERANCE)
    _assert_bands_are_well_formed(data)

    (setpoint,) = _apply_the_chain([data.iloc[0]], 0.0005)
    assert setpoint == pytest.approx(0.00725, abs=TOLERANCE)
    assert -0.0015 + setpoint == pytest.approx(0.00575, abs=TOLERANCE)
    (setpoint,) = _apply_the_chain([data.iloc[0]], 0.0003)
    assert setpoint == pytest.approx(0.0074, abs=TOLERANCE)


def test_off_the_kink_at_the_power_limit_follows_the_plan(app, db):
    """A charger at its power limit while importing, with feed-in below import, is off the kink and follows the plan.

    The charger (idle or 1.4 to 7.4 kW) meets 2 kW of surplus sun in each of two hourly slots and must hold 13 kWh after them.
    Import is cheaper in the first hour, so it charges its full 7.4 kW then, importing 5.4 kW, and the remaining 5.6 kW in the second hour.
    Absorbing clouds in the first slot would cut charging, to be bought back later at a higher price,
    and absorbing extra sun would take charging beyond the charger's limit.
    So the charger reacts (react 1, with every range the target leaves feasible), but its headroom lets clouds pass up to the 100 kW site capacity, 94.6 kW above the plan,
    and extra sun down to the price kink, 5.4 kW below it; beyond that, it finds no room above the plan: a cloud and extra sun both leave the setpoint at 7.4 kW.
    """
    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Reaction site (off the kink at the power limit)",
        consumption_prices=[49, 50],
        production_prices=[5, 5],
        load_kw=[-2, -2],
        n_hours=2,
    )
    data = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="100 kW",
        flex_model=[
            _charger(
                battery_power,
                **{
                    "soc-targets": [{"datetime": end.isoformat(), "value": "0.013 MWh"}]
                },
            )
        ],
        flex_context_extra={"relax-soc-constraints": False},
    )[battery_power.id]["data"]
    np.testing.assert_allclose(
        data["p"], [0.0074, 0.0056], atol=TOLERANCE, err_msg="plan"
    )
    np.testing.assert_allclose(data["react"], [1, 0], err_msg="react")
    np.testing.assert_allclose(data["band"].iloc[0], [(0.0056, 0.0074)], atol=TOLERANCE)
    _assert_bands_are_well_formed(data)

    row = data.iloc[0]
    reference = row["reference"]
    cloud = -0.0005  # 1.5 kW less sun than forecast
    assert _react(row, cloud - reference) == pytest.approx(0.0074, abs=TOLERANCE)
    extra_sun = -0.003
    assert _react(row, extra_sun - reference) == pytest.approx(0.0074, abs=TOLERANCE)


def test_off_the_kink_importing_absorbs_what_crosses_the_kink(app, db):
    """A charger inside its range while importing, with feed-in below import, absorbs only the extra sun that would make the site export, and follows the plan against clouds.

    The charger (idle or 1.4 to 7.4 kW) meets 2 kW of surplus sun in each of two hourly slots and must hold 6 kWh after them.
    Import is cheaper in the first hour, so it charges 4 kW then, importing 2 kW, and absorbs just the sun in the second hour.
    The first slot is off the kink: its band keeps every range the target leaves feasible, idle and [1.4, 7.4] kW,
    and its curve lets 1 kW of extra sun pass, leaving the setpoint at 4 kW, and a 1 kW cloud too.
    3 kW of extra sun raise it to 4.6 kW, not to the 5 kW that would hold the connection at zero:
    beyond 4.6 kW, the second slot would have less than the 1.4 kW the charger needs to charge at all.
    """
    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Reaction site (off the kink, importing)",
        consumption_prices=[49, 50],
        production_prices=[5, 5],
        load_kw=[-2, -2],
        n_hours=2,
    )
    data = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="100 kW",
        flex_model=[
            _charger(
                battery_power,
                **{
                    "soc-targets": [{"datetime": end.isoformat(), "value": "0.006 MWh"}]
                },
            )
        ],
        flex_context_extra={"relax-soc-constraints": False},
    )[battery_power.id]["data"]
    np.testing.assert_allclose(
        data["p"], [0.004, 0.002], atol=TOLERANCE, err_msg="plan"
    )
    assert data["react"].iloc[0] == 1
    np.testing.assert_allclose(
        data["reference"].iloc[0], -0.002, atol=TOLERANCE, err_msg="forecast"
    )
    np.testing.assert_allclose(
        data["band"].iloc[0], [(0, 0), (0.0014, 0.0074)], atol=TOLERANCE
    )
    _assert_bands_are_well_formed(data)

    row = data.iloc[0]
    reference = row["reference"]
    extra_sun = -0.003
    assert _react(row, extra_sun - reference) == pytest.approx(0.004, abs=TOLERANCE)
    more_sun = -0.005
    assert _react(row, more_sun - reference) == pytest.approx(0.0046, abs=TOLERANCE)
    cloud = -0.001
    assert _react(row, cloud - reference) == pytest.approx(0.004, abs=TOLERANCE)
    # Not a ratchet: the rule is fixed around the plan, so once the extra sun is gone the setpoint is the plan again.
    assert _react(row, reference - reference) == pytest.approx(0.004, abs=TOLERANCE)


def test_off_the_kink_exporting_absorbs_what_crosses_the_kink(
    app, db, no_value_after_the_schedule
):
    """A battery discharging while exporting, with feed-in below import, absorbs only the extra load that would make the site import, and follows the plan against extra production.

    The battery starts with 8 kWh. Feed-in pays 90 in the first hour, and a 3 kW load meets an import price of 100 in the second,
    so the battery discharges 5 kW in the first slot, all exported, and serves the load with the remaining 3 kWh in the second.
    The first slot is off the kink: its band is [-8, 10] kW, where the empty battery caps it below,
    and 1 kW of extra load leaves the setpoint at -5 kW, and 1 kW of extra production too.
    6 kW of extra load leave it at -5 kW as well: discharging 1 kWh more now saves importing it at 100 now, but costs importing it at 100 in the second slot, where the battery then lacks it.
    That is a tie, which the curve breaks towards the plan.
    The second slot holds the connection at zero, so it is at the kink and keeps its full band.
    """
    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Reaction site (off the kink, exporting)",
        consumption_prices=[100, 100],
        production_prices=[90, 5],
        load_kw=[0, 3],
        n_hours=2,
    )
    data = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="100 kW",
        flex_model=[
            _battery_flex_model(battery_power, **{"soc-at-start": "0.008 MWh"})
        ],
    )[battery_power.id]["data"]
    np.testing.assert_allclose(
        data["p"], [-0.005, -0.003], atol=TOLERANCE, err_msg="plan"
    )
    np.testing.assert_allclose(data["react"], [1, 1], err_msg="react")
    np.testing.assert_allclose(data["band"].iloc[0], [(-0.008, 0.010)], atol=TOLERANCE)
    np.testing.assert_allclose(data["band"].iloc[1], [(-0.003, 0.010)], atol=TOLERANCE)
    _assert_bands_are_well_formed(data)

    row = data.iloc[0]
    reference = row["reference"]
    extra_load = 0.001
    assert _react(row, extra_load - reference) == pytest.approx(-0.005, abs=TOLERANCE)
    more_load = 0.006
    assert _react(row, more_load - reference) == pytest.approx(-0.005, abs=TOLERANCE)
    extra_production = -0.001
    assert _react(row, extra_production - reference) == pytest.approx(
        -0.005, abs=TOLERANCE
    )
    # Not a ratchet: once the extra load is gone, the setpoint is the plan again.
    assert _react(row, reference - reference) == pytest.approx(-0.005, abs=TOLERANCE)


def test_off_the_kink_exporting_at_the_power_limit_follows_the_plan(
    app, db, no_value_after_the_schedule
):
    """A battery at its discharge limit while exporting, with feed-in below import, is off the kink and follows the plan.

    The mirror of the charger at its limit while importing: the battery starts full (20 kWh) and feed-in pays in both hours,
    so it discharges its full 10 kW in each, exporting all of it in the first hour and 7 kW next to a 3 kW load in the second.
    Absorbing extra production would cut discharging, energy that then earns less later,
    and absorbing extra load would take discharging beyond the battery's limit.
    So the battery reacts, but its headroom lets extra production pass down to the site capacity, 90 kW below the plan in the first slot,
    and extra load up to the price kink, 10 kW above it in the first slot; beyond that, it finds no room below the plan: extra production and extra load both leave the setpoint at -10 kW.
    """
    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Reaction site (off the kink at the discharge limit)",
        consumption_prices=[100, 100],
        production_prices=[90, 80],
        load_kw=[0, 3],
        n_hours=2,
    )
    data = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="100 kW",
        flex_model=[_battery_flex_model(battery_power, **{"soc-at-start": "0.02 MWh"})],
    )[battery_power.id]["data"]
    np.testing.assert_allclose(
        data["p"], [-0.010, -0.010], atol=TOLERANCE, err_msg="plan"
    )
    np.testing.assert_allclose(data["react"], [1, 1], err_msg="react")
    np.testing.assert_allclose(data["band"].iloc[0], [(-0.010, 0)], atol=TOLERANCE)
    np.testing.assert_allclose(data["band"].iloc[1], [(-0.010, 0.010)], atol=TOLERANCE)
    _assert_bands_are_well_formed(data)

    row = data.iloc[0]
    extra_production = -0.0015
    assert _react(row, extra_production) == pytest.approx(-0.010, abs=TOLERANCE)
    extra_load = 0.0015
    assert _react(row, extra_load) == pytest.approx(-0.010, abs=TOLERANCE)


def test_band_lists_every_feasible_range_within_its_modes(app, db):
    """A device with operation modes gets every range of its modes the plan leaves feasible, none spanning a hole.

    The battery can be off, consume between 2 and 5 kW, or produce between 2 and 5 kW;
    it serves a 3 kW load with the production price below the consumption price, so the connection is held at zero.
    """
    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Reaction site (operation modes)",
        consumption_prices="50 EUR/MWh",
        production_prices="5 EUR/MWh",
        load_kw=3,
    )
    modes = [
        {"consumption-range": ["0 kW", "0 kW"]},
        {"consumption-range": ["2 kW", "5 kW"]},
        {"production-range": ["2 kW", "5 kW"]},
    ]
    data = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="100 kW",
        flex_model=[
            _battery_flex_model(
                battery_power, **{"power-capacity": "5 kW", "operation-modes": modes}
            )
        ],
    )[battery_power.id]["data"]
    _assert_bands_are_well_formed(data)
    # The battery serves the load until its 5 kWh run out: three hours at 3 kW is more than it holds.
    assert (data["p"] < -TOLERANCE).any()
    signed_modes = [(-0.005, -0.002), (0, 0), (0.002, 0.005)]
    for _, row in data.iterrows():
        if row["p"] < -TOLERANCE:
            assert row["react"] == 1
            np.testing.assert_allclose(row["reference"], 0.003, atol=TOLERANCE)
            assert len(row["band"]) >= 2, "idling stays feasible besides discharging"
            for lo, hi in row["band"]:
                assert any(
                    mode_lo - TOLERANCE <= lo and hi <= mode_hi + TOLERANCE
                    for mode_lo, mode_hi in signed_modes
                ), f"range ({lo}, {hi}) spans a hole between the operation modes"


@pytest.mark.parametrize(
    ["internal_keys", "expected_react", "expected_band"],
    [
        # Only consumption-up: the band opens above the (idle) plan only.
        (
            {"reaction_directions": ["consumption-up"]},
            1,
            [(0, 0.010)],
        ),
        # Only production-up: the band opens below the plan, as far as the 5 kWh in stock allow.
        (
            {"reaction_directions": ["production-up"]},
            1,
            [(-0.005, 0)],
        ),
        # A device slower than one scheduling step gets react 0, and a band of just its plan.
        (
            {"reaction_time": timedelta(hours=2)},
            0,
            [(0, 0)],
        ),
        # A device that cannot move in any direction gets react 0 either.
        (
            {"reaction_directions": ["consumption-down"]},
            0,
            [(0, 0)],
        ),
    ],
)
def test_reaction_directions_and_time_gate_the_band_and_react(
    app, db, internal_keys, expected_react, expected_band
):
    """The internal reaction directions cut the band to the directions the device can move in, and a slow device gets react 0.

    A negative production price makes every slot a reacting slot, and idling the battery's unique optimum.
    """
    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name=f"Reaction site (reaction {sorted(internal_keys.items())})",
        consumption_prices="50 EUR/MWh",
        production_prices="-1 EUR/MWh",
        load_kw=None,
    )
    data = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="100 kW",
        internal_device_keys={0: internal_keys},
    )[battery_power.id]["data"]
    # With nothing to gain from charging or discharging, the battery idles.
    np.testing.assert_allclose(data["p"], 0, atol=TOLERANCE)
    np.testing.assert_allclose(data["react"], expected_react)
    np.testing.assert_allclose(data["band"].iloc[0], expected_band, atol=TOLERANCE)


def test_device_without_react_gets_no_rules(app, db):
    """Only devices with ``react`` set get reaction rules; a second battery without it gets none at all.

    A negative production price makes idling the batteries' unique optimum, with the connection held at zero.
    """
    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Reaction site (react per device)",
        consumption_prices="50 EUR/MWh",
        production_prices="-1 EUR/MWh",
        load_kw=None,
    )
    other_battery = (
        db.session.query(Sensor)
        .filter_by(name="other battery power", generic_asset=site)
        .one_or_none()
    )
    if other_battery is None:
        other_battery = Sensor(
            name="other battery power",
            generic_asset=site,
            unit="MW",
            event_resolution=RESOLUTION,
        )
        db.session.add(other_battery)
        db.session.commit()

    rules = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="100 kW",
        flex_model=[
            _battery_flex_model(battery_power),
            _battery_flex_model(other_battery, react=False),
        ],
    )
    np.testing.assert_allclose(rules[battery_power.id]["data"]["react"], 1)
    assert other_battery.id not in rules


@pytest.mark.parametrize("retrigger", [None, False])
def test_retrigger_flag_defaults_to_true(app, db, retrigger):
    """Each rule entry carries the retrigger flag, true unless the internal flex-context key says otherwise."""
    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name=f"Reaction site (retrigger {retrigger})",
        consumption_prices="50 EUR/MWh",
        production_prices="0 EUR/MWh",
        load_kw=None,
    )
    rule = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="100 kW",
        internal_context_keys=(
            {} if retrigger is None else {"retrigger_on_band_exit": retrigger}
        ),
    )[battery_power.id]
    assert rule["retrigger_on_band_exit"] is (True if retrigger is None else retrigger)


def test_no_reaction_rules_without_the_opt_in(app, db):
    """Without a device setting ``react``, the scheduler returns no reaction rules."""
    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Reaction site (no opt-in)",
        consumption_prices="50 EUR/MWh",
        production_prices="0 EUR/MWh",
        load_kw=None,
    )
    scheduler = StorageScheduler(
        asset_or_sensor=site,
        start=START,
        end=end,
        resolution=RESOLUTION,
        belief_time=START,
        flex_model=[_battery_flex_model(battery_power, react=False)],
        flex_context={**price_fields, "site-power-capacity": "100 kW"},
        return_multiple=True,
    )
    results = scheduler.compute()
    assert not [r for r in results if r["name"] == "reaction_rule"]


def _hourly_kw_sensor(db, site, name: str, values_kw: list[float]) -> Sensor:
    """A sensor on the site holding one hourly value per slot from START, in MW, given in kW.

    A sensor made before (by the same test under another solver backend) is returned as is.
    """
    sensor = (
        db.session.query(Sensor).filter_by(name=name, generic_asset=site).one_or_none()
    )
    if sensor is not None:
        return sensor
    sensor = Sensor(
        name=name, generic_asset=site, unit="MW", event_resolution=RESOLUTION
    )
    db.session.add(sensor)
    db.session.flush()
    source = get_or_create_model(
        DataSource, name="reaction test source", type="forecaster"
    )
    db.session.add_all(
        TimedBelief(
            sensor=sensor,
            source=source,
            event_start=START + i * RESOLUTION,
            belief_time=START,
            event_value=value / 1000,
        )
        for i, value in enumerate(values_kw)
    )
    db.session.commit()
    return sensor


def _curtailable_device(power: Sensor, forecast: Sensor, direction: str) -> dict:
    """A device without a state of charge that may move anything between idle and its forecast, in the given direction.

    For ``"production"`` it is PV that may produce up to its forecast, for ``"consumption"`` a load that may consume up to its forecast.
    """
    other = "consumption" if direction == "production" else "production"
    return {
        "sensor": power.id,
        "power-capacity": "10 kW",
        f"{other}-capacity": "0 kW",
        f"{direction}-capacity": {"sensor": forecast.id},
        "react": True,
    }


@pytest.mark.parametrize(
    "direction, relax",
    [
        ("production", None),
        ("production", False),
        ("consumption", None),
        ("consumption", False),
    ],
)
def test_site_capacity_is_a_kink_whether_breach_priced_or_hard(
    app, db, direction, relax
):
    """A site export (import) limit that the plan sits at is a capacity kink, whether it is breach-priced (the default) or hard.

    One hourly slot (powers in kW, consumption positive), a 100 kW site power capacity,
    and a 5 kW site production (consumption) capacity, breach-priced unless ``relax-site-capacity-constraints`` is false:

    - production: PV may produce up to its forecast of 8 kW next to a 1 kW load, and feed-in pays (50/30 EUR/MWh),
      so the PV curtails to 6 kW to hold the export at the 5 kW limit;
    - consumption: a load may consume up to its forecast of 6 kW next to a 2 kW uncontrolled load, and consuming earns money (-20/-30 EUR/MWh),
      so the load takes 3 kW to hold the import at the 5 kW limit.

    In both, the plan sits at the limit, so the device reacts (react 1) against the uncontrolled forecast,
    with the band from its forecast to idle, as at a binding hard capacity.
    Applying the client rule then brings the connection back to the limit, such as when the uncontrolled load drops (rises) by 2 kW.
    """
    sign = -1 if direction == "production" else 1
    uncontrolled_kw, forecast_kw, plan_kw = (
        (1, 8, -6) if direction == "production" else (2, 6, 3)
    )
    site, _, load_sensor, price_fields, end = _build_site(
        db,
        site_name=f"Reaction site (site {direction} capacity, relax {relax})",
        consumption_prices=[50] if direction == "production" else [-20],
        production_prices=[30] if direction == "production" else [-30],
        load_kw=[uncontrolled_kw],
        n_hours=1,
    )
    power = _hourly_kw_sensor(db, site, f"{direction} device power", [])
    forecast = _hourly_kw_sensor(
        db, site, f"{direction} device forecast", [forecast_kw]
    )
    flex_context_extra = {f"site-{direction}-capacity": "5 kW"}
    if relax is not None:
        flex_context_extra["relax-site-capacity-constraints"] = relax
    data = _compute_reaction(
        site,
        None,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="100 kW",
        flex_model=[_curtailable_device(power, forecast, direction)],
        flex_context_extra=flex_context_extra,
    )[power.id]["data"]

    np.testing.assert_allclose(data["p"], [plan_kw / 1000], atol=TOLERANCE)
    np.testing.assert_allclose(
        data["reference"], [uncontrolled_kw / 1000], atol=TOLERANCE
    )
    np.testing.assert_allclose(data["react"], [1], err_msg="react")
    np.testing.assert_allclose(
        data["band"].iloc[0], [sorted((0, sign * forecast_kw / 1000))], atol=TOLERANCE
    )
    _assert_bands_are_well_formed(data)

    # The uncontrolled power moves 2 kW away from the limit, and 2 kW towards it: the rule's setpoint brings the connection back to the limit.
    row = data.iloc[0]
    for deviation_kw in (-2 * sign, 2 * sign):
        m_uncontrolled = (uncontrolled_kw + deviation_kw) / 1000
        setpoint = _react(row, m_uncontrolled - row["reference"])
        assert m_uncontrolled + setpoint == pytest.approx(sign * 0.005, abs=TOLERANCE)


def test_planned_breach_of_a_site_capacity_is_off_the_kink(app, db):
    """Where the plan breaches a breach-priced site limit on purpose, it is off that capacity kink, so the device keeps to the plan's trade-off.

    One hourly slot (powers in kW, consumption positive), with a 5 kW site consumption capacity whose breach is priced low,
    so that consuming beyond it pays (-20/-30 EUR/MWh):
    a load that may consume up to its forecast of 6 kW, next to a 2 kW uncontrolled load, takes all 6 kW, importing 8 kW.
    Beyond the limit each kW costs the breach price on top of the energy price, and still pays, so there is no kink at the planned 8 kW:
    a rise of the uncontrolled load by 1 kW should not make the load curtail (a re-plan keeps it at 6 kW, importing 9 kW).
    Off the kink, its headroom reaches the nearest kink each way: the breached 5 kW limit, 3 kW below (on the way back, the cost bends at it again, nearer than the price kink at 0 kW),
    and the 100 kW site power capacity, 92 kW above (beyond the breached limit, it is no kink).
    """
    site, _, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Reaction site (planned site consumption breach)",
        consumption_prices=[-20],
        production_prices=[-30],
        load_kw=[2],
        n_hours=1,
    )
    power = _hourly_kw_sensor(db, site, "consumption device power", [])
    forecast = _hourly_kw_sensor(db, site, "consumption device forecast", [6])
    data = _compute_reaction(
        site,
        None,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="100 kW",
        flex_model=[_curtailable_device(power, forecast, "consumption")],
        flex_context_extra={
            "site-consumption-capacity": "5 kW",
            "site-consumption-breach-price": "0.001 EUR/kW",
        },
    )[power.id]["data"]

    np.testing.assert_allclose(data["p"], [0.006], atol=TOLERANCE)
    np.testing.assert_allclose(data["react"], [1], err_msg="react")
    np.testing.assert_allclose(data["band"].iloc[0], [(0, 0.006)], atol=TOLERANCE)
    _assert_bands_are_well_formed(data)

    row = data.iloc[0]
    m_uncontrolled = 0.003
    setpoint = _react(row, m_uncontrolled - row["reference"])
    assert m_uncontrolled + setpoint == pytest.approx(0.009, abs=TOLERANCE)


@pytest.mark.parametrize("direction", ["consumption", "production"])
def test_breached_site_capacity_bounds_the_headroom_on_the_way_back(app, db, direction):
    """A breach-priced site limit the plan breaches caps no headroom beyond it, but bounds the headroom on the way back towards it.

    One hourly slot (powers in kW, consumption positive), a 5 kW site consumption capacity breached at 30 EUR/MWh (and 30 EUR/MW for the peak),
    while consuming pays 20 EUR/MWh: below the limit, each kW earns, beyond it each kW costs 10 EUR/MWh more than it earns.
    An uncontrolled load of 8 kW breaches the limit by itself, so a load that may consume up to its forecast of 6 kW stays idle (not at its forecast, the edge of its band).
    The breached limit is no kink at the planned 8 kW, and the load is alone at the window's peak, so it is off the kink,
    with headroom down to the limit (3 kW below, nearer than the price kink at 0 kW) and up to the 100 kW site power capacity (92 kW above).
    A 4 kW drop of the uncontrolled load then makes the load consume the 1 kW beyond the headroom, holding the connection at the limit,
    as a re-plan with 4 kW of uncontrolled load does (it consumes up to the limit, where consuming stops paying).
    The production case mirrors it, with PV feeding in at 20 EUR/MWh next to 8 kW of uncontrolled production, against a 5 kW site production capacity.
    """
    sign = 1 if direction == "consumption" else -1

    def schedule(uncontrolled_kw: float, name: str) -> pd.DataFrame:
        site, _, load_sensor, price_fields, end = _build_site(
            db,
            site_name=f"Reaction site (breached {direction} capacity, {name})",
            consumption_prices=[-20] if direction == "consumption" else [50],
            production_prices=[-30] if direction == "consumption" else [20],
            load_kw=[sign * uncontrolled_kw],
            n_hours=1,
        )
        power = _hourly_kw_sensor(db, site, f"{direction} device power", [])
        forecast = _hourly_kw_sensor(db, site, f"{direction} device forecast", [6])
        return _compute_reaction(
            site,
            None,
            load_sensor,
            price_fields,
            end,
            site_power_capacity="100 kW",
            flex_model=[_curtailable_device(power, forecast, direction)],
            flex_context_extra={
                f"site-{direction}-capacity": "5 kW",
                f"site-{direction}-breach-price": "0.03 EUR/kW",
            },
        )[power.id]["data"]

    data = schedule(8, "plan")
    np.testing.assert_allclose(data["p"], [0], atol=TOLERANCE)
    np.testing.assert_allclose(data["react"], [1], err_msg="react")
    _assert_bands_are_well_formed(data)

    row = data.iloc[0]
    m_uncontrolled = sign * 0.004
    setpoint = _react(row, m_uncontrolled - row["reference"])
    assert setpoint == pytest.approx(sign * 0.001, abs=TOLERANCE)
    assert m_uncontrolled + setpoint == pytest.approx(sign * 0.005, abs=TOLERANCE)

    # A re-plan with the drop in the forecast does the same.
    np.testing.assert_allclose(
        schedule(4, "re-plan with a drop")["p"], [sign * 0.001], atol=TOLERANCE
    )


def _apply_the_chain(rows: list[pd.Series], deviation: float) -> list[float]:
    """The client rule for reacting devices in series, in flex-model order, given each device's rule for one slot.

    Each device absorbs what the devices before it could not:
    it takes the setpoint its curve gives for the deviation still left,
    and passes on the deviation minus what it moved.
    """
    setpoints = []
    for row in rows:
        setpoint = _react(row, deviation)
        deviation -= row["p"] - setpoint
        setpoints.append(setpoint)
    return setpoints


def _site_near_its_import_limit(
    db,
    site_name: str,
    soc_at_start_kwh: list[float],
    site_power_capacity: str,
    flex_context_extra: dict,
    battery_power_kw: list[float] | None = None,
    production_prices: list[float] | None = None,
    ev_reacts: bool = True,
) -> tuple[list[Sensor], dict[int, dict]]:
    """Schedule a site that imports just below a site capacity in its first hour, and return its batteries and its reaction rules by sensor ID.

    Two hourly slots (powers in kW, consumption positive), with import at 100 and 101 EUR/MWh, and feed-in at 10 EUR/MWh unless given otherwise,
    and an uncontrolled load of 1.5 kW, then 11 kW.
    An EV (listed first, reacting unless told otherwise) must charge 11 kWh in the first hour, so it charges at its 11 kW limit, and cannot discharge.
    Each battery (5 kW unless given otherwise, holding the given energy and room for 20 kWh) discharges into the dearer second hour first, as far as its power capacity allows,
    and the rest into the first hour, so the first hour imports 12.5 kW minus what is left.
    """
    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name=site_name,
        consumption_prices=[100, 101],
        production_prices=production_prices or [10, 10],
        load_kw=[1.5, 11],
        n_hours=2,
    )
    ev_power = _hourly_kw_sensor(db, site, "EV power", [])
    batteries = [battery_power] + [
        _hourly_kw_sensor(db, site, f"battery {b + 1} power", [])
        for b in range(1, len(soc_at_start_kwh))
    ]
    ev = {
        "sensor": ev_power.id,
        "power-capacity": "11 kW",
        "production-capacity": "0 kW",
        "soc-at-start": "0 MWh",
        "soc-min": "0 MWh",
        "soc-max": "0.011 MWh",
        "soc-targets": [
            {"datetime": (START + RESOLUTION).isoformat(), "value": "0.011 MWh"}
        ],
        "react": ev_reacts,
    }
    flex_model = [ev] + [
        _battery_flex_model(
            battery,
            **{"power-capacity": f"{power} kW", "soc-at-start": f"{soc / 1000} MWh"},
        )
        for battery, soc, power in zip(
            batteries,
            soc_at_start_kwh,
            battery_power_kw or [5] * len(soc_at_start_kwh),
        )
    ]
    rules = _compute_reaction(
        site,
        None,
        load_sensor,
        price_fields,
        end,
        site_power_capacity=site_power_capacity,
        flex_model=flex_model,
        flex_context_extra=flex_context_extra,
    )
    if not ev_reacts:
        assert ev_power.id not in rules
        return batteries, rules
    np.testing.assert_allclose(
        rules[ev_power.id]["data"]["p"].iloc[0], 0.011, atol=TOLERANCE, err_msg="EV"
    )
    np.testing.assert_allclose(rules[ev_power.id]["data"]["react"].iloc[0], 0)
    return batteries, rules


#: A breach-priced site import limit of 12 kW (site-power-capacity 17 kW), or a hard one.
SITE_IMPORT_LIMITS = {
    "breach-priced": ("17 kW", {"site-consumption-capacity": "12 kW"}),
    "hard": ("12 kW", {}),
}


@pytest.mark.parametrize("limit", SITE_IMPORT_LIMITS)
@pytest.mark.parametrize("battery_kwh, plan_kw", [(6.137, -1.137), (5.513, -0.513)])
def test_site_capacity_beyond_the_plan_absorbs_beyond_the_headroom(
    app, db, limit, battery_kwh, plan_kw
):
    """A site import limit just above an off-kink plan makes the battery absorb what a rise of the load would take beyond it.

    The first hour imports 12.5 kW minus the battery's discharge (see :func:`_site_near_its_import_limit`):
    with 6.137 kWh, the battery discharges 1.137 kW then, importing 11.363 kW, 637 W below the 12 kW limit;
    with 5.513 kWh, it discharges 0.513 kW, importing 11.987 kW, 13 W below it, outside the float tolerance.
    The plan is off the price kink at zero, so the battery lets a drop of the load pass down to it (the planned import below),
    and a rise up to the limit (headroom 637 or 13 W above), absorbing only what lies beyond either, within its whole band.
    A 2 kW rise of the uncontrolled load then takes the site to its limit and no further, and a 2 kW drop lowers its import by 2 kW.
    """
    site_power_capacity, flex_context_extra = SITE_IMPORT_LIMITS[limit]
    (battery,), rules = _site_near_its_import_limit(
        db,
        f"Reaction site (limit within reach, {limit}, {battery_kwh} kWh)",
        [battery_kwh],
        site_power_capacity,
        flex_context_extra,
    )
    data = rules[battery.id]["data"]
    np.testing.assert_allclose(data["p"].iloc[0], plan_kw / 1000, atol=TOLERANCE)
    np.testing.assert_allclose(data["react"].iloc[0], 1, err_msg="react")
    np.testing.assert_allclose(
        data["reference"].iloc[0], 0.0015, atol=TOLERANCE, err_msg="forecast"
    )
    np.testing.assert_allclose(data["band"].iloc[0], [(-0.005, 0.005)], atol=TOLERANCE)
    planned_import = 0.0125 + plan_kw / 1000
    _assert_bands_are_well_formed(data)

    row = data.iloc[0]
    for deviation, expected_import in (
        (0.002, 0.012),
        (-0.002, planned_import - 0.002),
        (0.0005, min(planned_import + 0.0005, 0.012)),
    ):
        (setpoint,) = _apply_the_chain([row], deviation)
        site_import = 0.0015 + deviation + 0.011 + setpoint
        assert site_import == pytest.approx(expected_import, abs=TOLERANCE)


@pytest.mark.parametrize("limit", SITE_IMPORT_LIMITS)
def test_flexible_device_without_react_is_part_of_the_reference(app, db, limit):
    """A flexible device without ``react`` is uncontrolled as the client sees it, so its plan is part of the reference.

    The site of :func:`test_site_capacity_beyond_the_plan_absorbs_beyond_the_headroom`, but with an EV that did not set ``react``:
    the client subtracts only the battery's power from the meter, so what it calls uncontrolled holds the EV too.
    The battery's reference is then the 1.5 kW load plus the EV's planned 11 kW, and its rule is otherwise the same.
    With the house as forecast and the EV as planned, the deviation is zero and the battery follows its plan.
    A 2 kW rise of the load takes the site to its limit and no further, as with a reacting EV.
    The EV stopping is a deviation of -11 kW, which keeps the connection above the price kink, so the battery lets it pass.
    """
    site_power_capacity, flex_context_extra = SITE_IMPORT_LIMITS[limit]
    (battery,), rules = _site_near_its_import_limit(
        db,
        f"Reaction site (EV without react, {limit})",
        [6.137],
        site_power_capacity,
        flex_context_extra,
        ev_reacts=False,
    )
    row = rules[battery.id]["data"].iloc[0]
    planned_import = 0.0125 - 0.001137
    np.testing.assert_allclose(row["p"], -0.001137, atol=TOLERANCE)
    np.testing.assert_allclose(row["react"], 1, err_msg="react")
    np.testing.assert_allclose(
        row["reference"], 0.0015 + 0.011, atol=TOLERANCE, err_msg="load and EV plan"
    )

    for load_rise, ev_power, expected_import in (
        (0, 0.011, planned_import),
        (0.002, 0.011, 0.012),
        (0, 0, planned_import - 0.011),
    ):
        # What the client measures as uncontrolled: the meter minus the battery's power.
        m_uncontrolled = 0.0015 + load_rise + ev_power
        (setpoint,) = _apply_the_chain([row], m_uncontrolled - row["reference"])
        site_import = m_uncontrolled + setpoint
        assert site_import == pytest.approx(expected_import, abs=TOLERANCE)


@pytest.mark.parametrize(
    "site_power_capacity, flex_context_extra, headroom_kw",
    [
        ("17 kW", {"site-consumption-capacity": "16 kW"}, 4.637),
        ("100 kW", {}, 88.637),
    ],
    ids=["just out of reach", "far away"],
)
def test_far_site_capacity_absorbs_only_beyond_its_distance(
    app, db, site_power_capacity, flex_context_extra, headroom_kw
):
    """A site import limit further from the plan than the battery could still discharge only matters to a rise of the load that would cross it.

    The battery discharges 1.137 kW in the first hour, importing 11.363 kW (see :func:`_site_near_its_import_limit`).
    A limit of 16 kW is 4.637 kW away, beyond the 3.863 kW the battery could still discharge, and one of 100 kW is 88.637 kW away.
    The battery gets its whole band and react 1, with the 11.363 kW to the price kink as headroom below and the limit's distance above:
    a 2 kW rise of the load leaves the battery at its plan, and only a rise beyond the limit's distance makes it discharge more.
    """
    (battery,), rules = _site_near_its_import_limit(
        db,
        f"Reaction site (limit out of reach, {site_power_capacity})",
        [6.137],
        site_power_capacity,
        flex_context_extra,
    )
    data = rules[battery.id]["data"]
    np.testing.assert_allclose(data["p"].iloc[0], -0.001137, atol=TOLERANCE)
    np.testing.assert_allclose(data["react"].iloc[0], 1, err_msg="react")
    np.testing.assert_allclose(data["band"].iloc[0], [(-0.005, 0.005)], atol=TOLERANCE)
    _assert_bands_are_well_formed(data)

    row = data.iloc[0]
    assert _react(row, 0.002) == pytest.approx(-0.001137, abs=TOLERANCE)
    assert _react(row, headroom_kw / 1000 + 0.001) == pytest.approx(
        -0.002137, abs=TOLERANCE
    )


@pytest.mark.parametrize("limit", SITE_IMPORT_LIMITS)
def test_chain_absorbs_what_would_cross_a_site_capacity(app, db, limit):
    """Two batteries in series absorb what would cross a site import limit.

    The first battery holds 6.137 kWh and the second 5 kWh (see :func:`_site_near_its_import_limit`):
    both discharge 5 kW into the dearer second hour, so only the first discharges in the first hour, 1.137 kW, importing 11.363 kW.
    Both get their whole band; the 12 kW limit is 637 W above the planned import.
    A 5 kW rise of the uncontrolled load lies 4.363 kW beyond the limit; the curves leave it all to the second battery, as a kWh discharged now by either is missing in the second hour alike,
    so the site imports 12 kW, at the limit.
    A 0.5 kW rise stays within the limit, so neither battery moves.
    """
    site_power_capacity, flex_context_extra = SITE_IMPORT_LIMITS[limit]
    batteries, rules = _site_near_its_import_limit(
        db,
        f"Reaction site (limit within reach of a chain, {limit})",
        [6.137, 5],
        site_power_capacity,
        flex_context_extra,
    )
    rows = [rules[battery.id]["data"].iloc[0] for battery in batteries]
    np.testing.assert_allclose(
        [row["p"] for row in rows], [-0.001137, 0], atol=TOLERANCE
    )
    np.testing.assert_allclose([row["react"] for row in rows], [1, 1])
    for row in rows:
        np.testing.assert_allclose(row["band"], [(-0.005, 0.005)], atol=TOLERANCE)

    setpoints = _apply_the_chain(rows, 0.005)
    np.testing.assert_allclose(setpoints, [-0.001137, -0.004363], atol=TOLERANCE)
    site_import = 0.0015 + 0.005 + 0.011 + sum(setpoints)
    assert site_import == pytest.approx(0.012, abs=TOLERANCE)

    setpoints = _apply_the_chain(rows, 0.0005)
    np.testing.assert_allclose(setpoints, [-0.001137, 0], atol=TOLERANCE)


@pytest.mark.parametrize("limit", SITE_IMPORT_LIMITS)
def test_chain_absorbs_what_would_cross_a_site_capacity_beyond_each_battery(
    app, db, limit
):
    """A site import limit beyond what either battery could still discharge, but not beyond both together, makes both absorb what would cross it.

    A 1.5 kW battery holds 2.637 kWh and a 0.5 kW battery 0.5 kWh (see :func:`_site_near_its_import_limit`):
    both discharge at their limit into the dearer second hour, so only the first discharges in the first hour, 1.137 kW, importing 11.363 kW.
    The 12 kW limit is 0.637 kW away, more than either battery could still discharge (0.363 and 0.5 kW), but less than both together (0.863 kW).
    A 1.2 kW rise of the uncontrolled load lies 0.563 kW beyond the limit: the first battery absorbs 0.063 kW of it, and the second its remaining 0.5 kW,
    so the site imports 12 kW, at the limit.
    """
    site_power_capacity, flex_context_extra = SITE_IMPORT_LIMITS[limit]
    batteries, rules = _site_near_its_import_limit(
        db,
        f"Reaction site (limit within combined reach, {limit})",
        [2.637, 0.5],
        site_power_capacity,
        flex_context_extra,
        battery_power_kw=[1.5, 0.5],
    )
    rows = [rules[battery.id]["data"].iloc[0] for battery in batteries]
    np.testing.assert_allclose(
        [row["p"] for row in rows], [-0.001137, 0], atol=TOLERANCE
    )
    np.testing.assert_allclose([row["react"] for row in rows], [1, 1])
    np.testing.assert_allclose(rows[0]["band"], [(-0.0015, 0.0015)], atol=TOLERANCE)
    np.testing.assert_allclose(rows[1]["band"], [(-0.0005, 0.0005)], atol=TOLERANCE)

    setpoints = _apply_the_chain(rows, 0.0012)
    np.testing.assert_allclose(setpoints, [-0.0012, -0.0005], atol=TOLERANCE)
    site_import = 0.0015 + 0.0012 + 0.011 + sum(setpoints)
    assert site_import == pytest.approx(0.012, abs=TOLERANCE)


@pytest.mark.parametrize(
    "site_power_capacity, flex_context_extra, headroom_kw",
    [
        (*SITE_IMPORT_LIMITS["breach-priced"], (-28.363, 0.637)),
        (*SITE_IMPORT_LIMITS["hard"], (-23.363, 0.637)),
        ("100 kW", {}, (-111.363, 88.637)),
    ],
    ids=["breach-priced", "hard", "far away"],
)
def test_absorbs_what_would_cross_a_site_capacity_without_a_price_kink(
    app, db, site_power_capacity, flex_context_extra, headroom_kw
):
    """Where feed-in pays as much as import, there is no price kink, and the site capacities on both sides set the headroom.

    The battery discharges 1.137 kW in the first hour, importing 11.363 kW (see :func:`_site_near_its_import_limit`),
    now with feed-in priced like import (100 and 101 EUR/MWh), so there is no price kink.
    It reacts with its whole band against the forecast, letting pass every deviation that keeps the connection within the site capacities:
    the import limit above (12 kW, 0.637 kW away, or 100 kW) and the export limit below (the 17 kW site power capacity, or the 12 or 100 kW one).
    A 2 kW rise of the uncontrolled load takes the site up to a 12 kW limit and no further, or leaves the battery at its plan with the limit far away,
    and a 2 kW drop leaves the battery at its plan.
    """
    (battery,), rules = _site_near_its_import_limit(
        db,
        f"Reaction site (no price kink, {site_power_capacity}, {len(flex_context_extra)})",
        [6.137],
        site_power_capacity,
        flex_context_extra,
        production_prices=[100, 101],
    )
    data = rules[battery.id]["data"]
    np.testing.assert_allclose(data["p"].iloc[0], -0.001137, atol=TOLERANCE)
    np.testing.assert_allclose(
        data["reference"].iloc[0], 0.0015, atol=TOLERANCE, err_msg="forecast"
    )
    _assert_bands_are_well_formed(data)
    np.testing.assert_allclose(data["react"].iloc[0], 1, err_msg="react")
    np.testing.assert_allclose(data["band"].iloc[0], [(-0.005, 0.005)], atol=TOLERANCE)
    row = data.iloc[0]
    for deviation in (0.002, -0.002):
        (setpoint,) = _apply_the_chain([row], deviation)
        site_import = 0.0015 + deviation + 0.011 + setpoint
        assert site_import == pytest.approx(
            min(0.011363 + deviation, 0.011363 + headroom_kw[1] / 1000),
            abs=TOLERANCE,
        )


def test_big_battery_lets_a_far_site_capacity_pass(app, db):
    """A big battery without a price kink lets every deviation pass that keeps the connection within a site capacity 13 kW away.

    A full 20 kW battery holds 20 kWh, with feed-in priced like import (see :func:`_site_near_its_import_limit`):
    it discharges all of it into the dearer second hour, so the first hour imports 12.5 kW, 13 kW below a 25.5 kW import limit.
    The battery could move 20 kW down against a rise of the load, enough to hold the planned connection power against any deviation up to the limit,
    yet its headroom lets a 5 kW rise pass, and only the 1 kW beyond the limit's distance of a 14 kW rise makes it discharge.
    """
    (battery,), rules = _site_near_its_import_limit(
        db,
        "Reaction site (big battery, far limit)",
        [20],
        "30 kW",
        {"site-consumption-capacity": "25.5 kW"},
        battery_power_kw=[20],
        production_prices=[100, 101],
    )
    data = rules[battery.id]["data"]
    np.testing.assert_allclose(data["p"].iloc[0], 0, atol=TOLERANCE)
    np.testing.assert_allclose(data["react"].iloc[0], 1, err_msg="react")
    np.testing.assert_allclose(data["band"].iloc[0], [(-0.020, 0)], atol=TOLERANCE)
    row = data.iloc[0]
    assert _react(row, 0.005) == pytest.approx(0, abs=TOLERANCE)
    assert _react(row, 0.014) == pytest.approx(-0.001, abs=TOLERANCE)


@pytest.mark.parametrize("load_kw", [3, 1])
def test_idle_charger_without_a_use_for_energy_lets_extra_sun_pass(app, db, load_kw):
    """An idle charger off the kink, whose energy has no later use, lets extra sun pass, even where it makes the site export.

    A load imports at 50 EUR/MWh with feed-in at 5, and nothing pays the charger (idle or 1.4 to 7.4 kW) to charge, so it idles.
    Extra sun that makes the site export only earns the feed-in price, but charging it would earn nothing at all, so the curve stays at idle,
    whether the price kink at zero is more (3 kW) or less (1 kW) than the charger's 1.4 kW step away.
    """
    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name=f"Reaction site (idle charger off the kink, {load_kw} kW)",
        consumption_prices="50 EUR/MWh",
        production_prices="5 EUR/MWh",
        load_kw=load_kw,
        n_hours=1,
    )
    data = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="100 kW",
        flex_model=[_charger(battery_power)],
    )[battery_power.id]["data"]
    row = data.iloc[0]
    np.testing.assert_allclose(row["p"], 0, atol=TOLERANCE, err_msg="plan")
    _assert_bands_are_well_formed(data)
    for extra_sun_kw in (load_kw + 0.1, load_kw + 1.5, 1.4):
        assert _react(row, -extra_sun_kw / 1000) == 0


@pytest.mark.parametrize(
    "site_power_capacity, flex_context_extra",
    [("12 kW", {}), ("100 kW", {"site-production-capacity": "12 kW"})],
    ids=["hard", "breach-priced"],
)
def test_idle_charger_starts_charging_before_the_connection_crosses_a_site_capacity(
    app, db, site_power_capacity, flex_context_extra
):
    """An idle charger off the kink starts charging before extra sun takes the export past a site capacity.

    The site exports 10 kW of sun, with a 12 kW export limit (hard, or breach-priced) 2 kW below the connection, and the price kink at zero above it.
    Feed-in pays 5 EUR/MWh, so the charger (idle or 1.4 to 7.4 kW) idles.
    Its curve jumps to the charger's smallest step, 1.4 kW, by the time extra sun would take the connection past the limit,
    rather than leaving the site to export beyond the limit; it charges no more than that, as the stored energy has no later use.
    """
    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name=f"Reaction site (idle charger near an export limit, {site_power_capacity})",
        consumption_prices="50 EUR/MWh",
        production_prices="5 EUR/MWh",
        load_kw=-10,
        n_hours=1,
    )
    data = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity=site_power_capacity,
        flex_model=[_charger(battery_power)],
        flex_context_extra=flex_context_extra,
    )[battery_power.id]["data"]
    row = data.iloc[0]
    np.testing.assert_allclose(row["p"], 0, atol=TOLERANCE, err_msg="plan")
    assert row["react"] == 1
    _assert_bands_are_well_formed(data)
    # Extra sun 0.5 kW beyond the limit: the charger charges 1.4 kW, and the site exports 11.1 kW, within the limit.
    setpoint = _react(row, -0.0025)
    assert setpoint == pytest.approx(0.0014, abs=TOLERANCE)
    assert -0.01 - 0.0025 + setpoint >= -0.012 - TOLERANCE
    # Extra sun that keeps the export 1.4 kW or more within the limit leaves the charger idle.
    assert _react(row, -0.0006) == 0


def _two_slot_breach(
    db,
    direction: str,
    uncontrolled_kw: list[float],
    forecast_kw: list[float],
    breach_price: str,
    name: str,
) -> pd.DataFrame:
    """Two hourly slots with a 5 kW site consumption (production) capacity at the given breach price, and a curtailable device in that direction.

    Consumption pays (-20/-30 EUR/MWh) for a load; feeding in pays (50/20 EUR/MWh) for PV.
    ``uncontrolled_kw`` and ``forecast_kw`` are per slot, in kW, consumption positive (the forecast of PV as a positive production).
    Returns the device's reaction rule data.
    """
    consumption = direction == "consumption"
    site, _, load_sensor, price_fields, end = _build_site(
        db,
        site_name=f"Reaction site (two-slot {direction} breach, {name})",
        consumption_prices=[-20, -20] if consumption else [50, 50],
        production_prices=[-30, -30] if consumption else [20, 20],
        load_kw=uncontrolled_kw,
        n_hours=2,
    )
    power = _hourly_kw_sensor(db, site, f"{direction} device power", [])
    forecast = _hourly_kw_sensor(db, site, f"{direction} device forecast", forecast_kw)
    return _compute_reaction(
        site,
        None,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="100 kW",
        flex_model=[_curtailable_device(power, forecast, direction)],
        flex_context_extra={
            f"site-{direction}-capacity": "5 kW",
            f"site-{direction}-breach-price": breach_price,
        },
    )[power.id]["data"]


def _connection_under_the_rule(row: pd.Series, m_uncontrolled_kw: float) -> float:
    """The connection power (kW) the device's curve makes of a measured uncontrolled power (kW)."""
    m_uncontrolled = m_uncontrolled_kw / 1000
    return 1000 * (m_uncontrolled + _react(row, m_uncontrolled - row["reference"]))


def test_planned_breach_below_the_window_peak_or_at_an_untraded_peak_is_off_the_kink(
    app, db
):
    """A planned breach of 3 kW in one slot and 2 kW in the other, each at the load's forecast, is off the kink in both slots.

    Two hourly slots (powers in kW, consumption positive), a 5 kW site consumption capacity whose breach is priced low (1 EUR/MWh, and 1 EUR/MW for the peak),
    so that consuming beyond it pays (-20/-30 EUR/MWh): a load next to an uncontrolled 2 kW takes its whole forecast, 6 kW in the first slot and 5 kW in the second.
    The second slot is below the window's peak breach, so a rise there costs only the energy and breach prices, which still pay.
    The first slot is alone at the peak, so a drop there would lower the peak as much as a rise raises it: the peak price is no kink there.
    (Nor did the plan trade the peak against the load, which went as far as it goes:
    a re-plan with a 1 kW rise keeps the load at 6 kW, as the peak price is below the load's earnings.)
    In both slots, a 1 kW rise of the uncontrolled load imports 1 kW more.
    """
    data = _two_slot_breach(
        db, "consumption", [2, 2], [6, 5], "0.001 EUR/kW", "peak at the load's edge"
    )
    np.testing.assert_allclose(data["p"], [0.006, 0.005], atol=TOLERANCE)
    _assert_bands_are_well_formed(data)
    for t, planned_kw in enumerate((8, 7)):
        assert _connection_under_the_rule(data.iloc[t], 3) == pytest.approx(
            planned_kw + 1, abs=1e-3
        )


@pytest.mark.parametrize("direction", ["consumption", "production"])
def test_planned_breach_at_a_traded_window_peak_holds_the_planned_connection_power(
    app, db, direction
):
    """Where the plan traded the window's peak breach against a device, each slot at that peak (a tie) holds the planned connection power.

    Two hourly slots (powers in kW, consumption positive), a 5 kW site consumption capacity breached at 12 EUR/MWh (and 12 EUR/MW for the peak),
    while consuming pays 20 EUR/MWh: each kW beyond the limit earns 8 EUR/MWh, but raising the window's peak by 1 kW costs 12 EUR.
    Next to 2 kW and 3 kW of uncontrolled load, a load may consume up to 6 kW and 4 kW:
    the plan raises the peak to 2 kW, as both slots earn from it (16 EUR), but not to the 3 kW the first slot could reach (only 8 EUR).
    So it imports 7 kW in both slots, the first load at 5 kW (below its forecast, so the plan traded the peak there) and the second at its 4 kW forecast.
    A 1 kW rise of the uncontrolled load in either slot would raise the peak, which a re-plan avoids by curtailing that slot's load by 1 kW:
    so both slots are on the kink (react 1, against the 2 and 3 kW forecast).
    Whether their curves hold the planned 7 kW is :func:`test_curve_holds_a_traded_window_peak`.
    The production case mirrors it, with PV feeding in at 20 EUR/MWh, next to 2 kW and 3 kW of uncontrolled production.
    """
    sign = 1 if direction == "consumption" else -1
    data = _two_slot_breach(
        db,
        direction,
        [sign * 2, sign * 3],
        [6, 4],
        "0.012 EUR/kW",
        "traded peak",
    )
    np.testing.assert_allclose(data["p"], [sign * 0.005, sign * 0.004], atol=TOLERANCE)
    np.testing.assert_allclose(data["react"], [1, 1], err_msg="react")
    np.testing.assert_allclose(
        data["reference"], [sign * 0.002, sign * 0.003], atol=TOLERANCE
    )
    _assert_bands_are_well_formed(data)

    # A re-plan with the rise in the first slot curtails the load there.
    replan = _two_slot_breach(
        db,
        direction,
        [sign * 3, sign * 3],
        [6, 4],
        "0.012 EUR/kW",
        "traded peak, re-plan with a rise",
    )
    np.testing.assert_allclose(
        replan["p"], [sign * 0.004, sign * 0.004], atol=TOLERANCE
    )


@pytest.mark.parametrize("direction", ["consumption", "production"])
def test_curve_holds_a_traded_window_peak(app, db, direction):
    """The site of :func:`test_planned_breach_at_a_traded_window_peak_holds_the_planned_connection_power`: a 1 kW rise of the uncontrolled load in either slot should leave the connection at the planned 7 kW."""
    sign = 1 if direction == "consumption" else -1
    data = _two_slot_breach(
        db,
        direction,
        [sign * 2, sign * 3],
        [6, 4],
        "0.012 EUR/kW",
        "traded peak, curve",
    )
    for t, uncontrolled_kw in enumerate((2, 3)):
        assert _connection_under_the_rule(
            data.iloc[t], sign * (uncontrolled_kw + 1)
        ) == pytest.approx(sign * 7, abs=1e-3)


def test_peak_breach_hold_needs_a_tie_a_peak_price_and_a_traded_peak():
    """The planned connection power is a kink at the window's peak breach only where slots tie at it, the peak is priced, and the plan traded it.

    One commodity over three slots with a soft consumption capacity of 5 (as the scheduler's commitments name it),
    and planned connection powers with a breach of 3 at the peak, given per case, as is where a device had room to move the connection up or down.
    """
    n = 3

    def commitments(any_price: float) -> list:
        return [
            SimpleNamespace(
                name="electricity any consumption breach",
                quantity=np.full(n, 5.0),
                upwards_deviation_price=np.full(n, any_price),
                group=np.zeros(n, dtype=int),
            ),
            SimpleNamespace(
                name="electricity all consumption breaches",
                quantity=np.full(n, 5.0),
                upwards_deviation_price=np.full(n, 1.0),
            ),
        ]

    # Only the kinks are computed, so the scheduler needs no asset or flex config.
    scheduler = StorageScheduler.__new__(StorageScheduler)
    scheduler.ems_constraint_groups = None

    def capacity_kink(
        net: list[float],
        any_price: float,
        room_up: list[bool],
        room_down: list[bool],
    ) -> np.ndarray:
        _, kinks = scheduler._intended_connection_power(
            {"electricity": [0]},
            [pd.Series(net)],
            [],
            commitments(any_price),
            TOLERANCE,
            room={"electricity": (np.array(room_up), np.array(room_down))},
        )
        return kinks["electricity"]

    tie = [8.0, 7.0, 8.0]
    some, none = [True, False, False], [False] * n
    # Tied, priced and traded (room both ways in a slot at the peak): both slots at the peak hold, the one below it does not.
    np.testing.assert_array_equal(capacity_kink(tie, 1.0, some, some), [8, np.nan, 8])
    # Room both ways only below the peak, or only one way at it: the peak was not traded.
    below = [False, True, False]
    np.testing.assert_array_equal(capacity_kink(tie, 1.0, below, below), [np.nan] * 3)
    np.testing.assert_array_equal(capacity_kink(tie, 1.0, some, none), [np.nan] * 3)
    np.testing.assert_array_equal(capacity_kink(tie, 1.0, none, some), [np.nan] * 3)
    # A zero peak price: no kink at the peak.
    np.testing.assert_array_equal(capacity_kink(tie, 0.0, some, some), [np.nan] * 3)
    # A slot alone at the peak: no kink there, though traded.
    np.testing.assert_array_equal(
        capacity_kink([8.0, 7.0, 6.0], 1.0, some, some), [np.nan] * 3
    )


@pytest.mark.parametrize(
    "load_kw, pump_kw, capacity_kw",
    [(7, 3, 10), (500, 250, 750)],
    ids=["3 kW", "250 kW"],
)
def test_hard_site_capacity_is_a_constraint_not_a_price(
    app, db, load_kw, pump_kw, capacity_kw
):
    """An on/off heat pump planned on, with a hard state-of-charge target and the site at its hard import capacity, switches off as soon as the uncontrolled load rises.

    One hourly slot of two (powers in kW, consumption positive): the pump (0 or ``pump_kw``) must reach its target by the end of the second hour,
    and import is dearer then, so it runs in the first hour, where the uncontrolled load fills the rest of the hard ``capacity_kw``.
    The hard target makes the energy worth a lot to the pump, but no price for it may take the connection past a hard capacity:
    the curve jumps off at exactly zero deviation, and with any rise of the load the connection stays within the capacity.
    """
    site, pump, load, price_fields, end = _build_site(
        db,
        site_name=f"Reaction site (on/off pump at a hard capacity of {capacity_kw} kW)",
        consumption_prices=[10, 100],
        production_prices=[5, 5],
        load_kw=load_kw,
        n_hours=2,
    )
    flex_model = _battery_flex_model(
        pump,
        **{
            "power-capacity": f"{pump_kw} kW",
            "soc-at-start": "0 MWh",
            "soc-max": f"{pump_kw / 1000} MWh",
            "soc-targets": [
                {
                    "datetime": (START + 2 * RESOLUTION).isoformat(),
                    "value": f"{pump_kw / 1000} MWh",
                }
            ],
            "operation-modes": [
                {"consumption-range": ["0 kW", "0 kW"]},
                {"consumption-range": [f"{pump_kw} kW", f"{pump_kw} kW"]},
            ],
        },
    )
    row = _compute_reaction(
        site,
        pump,
        load,
        price_fields,
        end,
        site_power_capacity=f"{capacity_kw} kW",
        flex_model=[flex_model],
    )[pump.id]["data"].iloc[0]
    assert row["p"] == pytest.approx(pump_kw / 1000, abs=TOLERANCE)
    deviations, powers = row["curve"]
    curve = [[float(d), float(s)] for d, s in zip(deviations, powers)]
    jumps = [
        d0
        for (d0, s0), (d1, s1) in zip(curve, curve[1:])
        if d0 == d1 and s0 == pytest.approx(pump_kw / 1000) and s1 == 0
    ]
    assert jumps == [pytest.approx(0, abs=1e-9)], curve
    for rise_kw in (0.001, 0.01, 1):
        setpoint = evaluate_curve(curve, rise_kw / 1000)
        assert setpoint == 0
        assert row["reference"] + rise_kw / 1000 + setpoint <= capacity_kw / 1000


@pytest.mark.parametrize(
    "trigger, order",
    [
        ([], ["A", "B"]),
        (["B"], ["A", "B"]),
        (["B", "A"], ["B", "A"]),
    ],
    ids=["stored-only", "stored-first", "trigger-order"],
)
def test_devices_react_in_flex_model_order_which_a_trigger_can_set(
    app, db, no_value_after_the_schedule, trigger, order
):
    """Two equal batteries on child assets A and B, each with its flex-model stored on the asset, react in the order of the merged flex-model (as documented).

    Without flex-models in the trigger, that is the asset tree (A before B, by asset ID).
    A device with a flex-model only on its asset comes before the trigger's devices.
    Listing every device in the trigger, by just its ``asset``, sets the order, and the rest of each flex-model comes from the asset.
    The order decides which battery takes a deviation, but not how much the two take together.
    """
    site, _, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Reaction order (two batteries on child assets)",
        consumption_prices=[60, 50],
        production_prices=[5, 5],
        load_kw=[1, 1],
        n_hours=2,
    )
    batteries = {}
    for name in ("A", "B"):
        asset = (
            db.session.query(GenericAsset)
            .filter_by(name=f"battery {name}", parent_asset_id=site.id)
            .one_or_none()
        )
        if asset is None:
            asset = GenericAsset(
                name=f"battery {name}",
                generic_asset_type=site.generic_asset_type,
                parent_asset_id=site.id,
            )
            db.session.add(asset)
            db.session.flush()
            sensor = Sensor(
                name="power",
                generic_asset=asset,
                unit="MW",
                event_resolution=RESOLUTION,
            )
            db.session.add(sensor)
            db.session.flush()
            asset.flex_model = _battery_flex_model(sensor)
            db.session.commit()
        batteries[name] = asset
    assert batteries["A"].id < batteries["B"].id
    scheduler = StorageScheduler(
        asset_or_sensor=site,
        start=START,
        end=end,
        resolution=RESOLUTION,
        belief_time=START,
        flex_model=[{"asset": batteries[name].id} for name in trigger],
        flex_context={
            **price_fields,
            "inflexible-consumption": [{"sensor": load_sensor.id}],
        },
        return_multiple=True,
    )
    scheduler.deserialize_config()
    assert [device["asset"] for device in scheduler.flex_model] == [
        batteries[name] for name in order
    ]
    rules = [r for r in scheduler.compute() if r["name"] == "reaction_rule"]
    assert [rule["sensor"].generic_asset.name for rule in rules] == [
        f"battery {name}" for name in order
    ]
    for deviation in (-0.002, 0.002):
        # The client walks the chain: each battery gets what the ones before it left.
        residual = deviation
        moves = []
        for rule in rules:
            row = rule["data"].iloc[0]
            setpoint = evaluate_curve(
                [list(point) for point in zip(*row["curve"])], residual
            )
            moves.append(setpoint - row["p"])
            residual += setpoint - row["p"]
        # Together the batteries absorb the whole deviation; here, the second in the chain takes it all.
        assert sum(moves) == pytest.approx(-deviation, abs=1e-9)
        assert moves == [
            pytest.approx(0, abs=1e-9),
            pytest.approx(-deviation, abs=1e-9),
        ]


#: Spot prices per hour of a winter day (EUR/MWh): cheap at night, a dip at midday, dear in the evening.
WINTER_SPOT = [80, 70, 70, 60, 60, 70, 100, 160, 180, 140, 80, 30,
               0, -10, 10, 50, 120, 220, 260, 240, 180, 140, 110, 90]  # fmt: skip


@pytest.mark.parametrize("price_scale", [1, 0.01])
def test_curves_never_rise_where_a_battery_values_its_energy_a_hair_below_the_price(
    app, db, price_scale
):
    """A battery without operation modes, behind a load with an evening hump, over a day of quarter-hours with varying prices and export 100 EUR/MWh below import (both scaled alike).

    In some slots the plan holds the site at the price kink, where the preference for a full storage sooner leaves the battery's value of energy a hair off the connection's price.
    Its curves must still be continuous and never rise, each piece absorbing nothing or one-to-one, at any price scale.
    """
    quarter = timedelta(minutes=15)
    hours = [h for h in range(24) for _ in range(4)]
    load_kw = [
        round(1.5 + 2.0 * max(0.0, np.sin(np.pi * (q / 4 - 16) / 6)), 3)
        for q in range(96)
    ]
    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name=f"Reaction site (winter day, prices x{price_scale})",
        consumption_prices=[price_scale * WINTER_SPOT[h] for h in hours],
        production_prices=[price_scale * (WINTER_SPOT[h] - 100) for h in hours],
        load_kw=load_kw,
        n_hours=96,
        resolution=quarter,
    )
    flex_model = [
        _battery_flex_model(
            battery_power,
            **{
                "power-capacity": "5 kW",
                "soc-at-start": "5 kWh",
                "soc-min": "1 kWh",
                "soc-max": "10 kWh",
            },
        )
    ]
    data = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity=None,
        flex_model=flex_model,
        resolution=quarter,
    )[battery_power.id]["data"]
    curves = [curve for curve in data["curve"] if curve is not None]
    assert curves, "the battery reacts somewhere"
    for deviations, powers in curves:
        curve = list(zip(deviations, powers))
        assert len(set(deviations)) == len(deviations), f"a jump: {curve}"
        for (d0, p0), (d1, p1) in zip(curve, curve[1:]):
            slope = (p1 - p0) / (d1 - d0)
            assert slope == pytest.approx(0, abs=1e-3) or slope == pytest.approx(
                -1, abs=1e-3
            ), f"a piece of slope {slope}: {curve}"


@pytest.mark.parametrize("direction", ["consumption", "production"])
@pytest.mark.parametrize(
    "load_kw", [None, 0], ids=["alone on its connection", "next to a load"]
)
def test_curve_does_not_absorb_past_a_breach_priced_device_capacity(
    app, db, direction, load_kw
):
    """A battery with a breach-priced consumption (or production) capacity below its power capacity reacts up to that capacity, not past it, though its band reaches further.

    Two hourly slots (powers in kW, consumption positive), with a power capacity of 10 and a capacity of 4 in the given direction, at a breach price of 1000 EUR/MW.
    Consumption: the empty battery charges cheaply in the first hour (import 10, feed-in 5 EUR/MWh) and sells in the second (feed-in 90), so its plan is 4 and -4;
    its production capacity is set to its power capacity, as a consumption capacity alone would leave it none.
    Then 6 kW of extra sun in the first hour would push the battery to charge past its capacity, to keep the site from exporting it.
    Production: the battery, holding 10 kWh, sells in both hours (feed-in 90, import 100), so its plan is -4 and -4;
    its consumption capacity is set to its power capacity.
    Then 6 kW of extra load in the first hour would push the battery to discharge past its capacity, to keep the site from importing it.
    A breach-priced capacity is soft, so it does not narrow the band: in the first slot the band reaches the power capacity of 10.
    But each kW past the capacity costs 1000 EUR/MW per hour, far more than the 100 EUR/MWh at most that it would save,
    so the curve keeps the battery at its capacity.
    The battery is alone on its connection, or next to a load (of zero), so that it is not the connection's only device.
    """
    sign = 1 if direction == "consumption" else -1
    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name=f"Reaction site (breach-priced device {direction} capacity, load {load_kw})",
        consumption_prices=[10, 100] if direction == "consumption" else [100, 100],
        production_prices=[5, 90] if direction == "consumption" else [90, 90],
        load_kw=load_kw,
        n_hours=2,
    )
    other = "production" if direction == "consumption" else "consumption"
    flex_model = _battery_flex_model(
        battery_power,
        **{
            "soc-at-start": "0 MWh" if direction == "consumption" else "0.01 MWh",
            f"{direction}-capacity": "4 kW",
            f"{other}-capacity": "10 kW",
        },
    )
    data = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="100 kW",
        flex_model=[flex_model],
        flex_context_extra={f"{direction}-breach-price": "1000 EUR/MW"},
    )[battery_power.id]["data"]
    capacity = 0.004
    np.testing.assert_allclose(
        data["p"],
        [capacity, -capacity] if direction == "consumption" else [-capacity] * 2,
        atol=TOLERANCE,
        err_msg="plan",
    )
    row = data.iloc[0]
    # The band reaches past the soft capacity, so only the curve can keep the battery within it.
    assert sign * (
        row["band"][-1][1] if sign > 0 else row["band"][0][0]
    ) == pytest.approx(0.010, abs=TOLERANCE), row["band"]
    assert row["curve"] is not None
    curve = [[float(d), float(s)] for d, s in zip(*row["curve"])]
    for surprise_kw in (1, 2, 6, 10):
        # Extra sun pushes the battery to charge more, extra load to discharge more.
        setpoint = evaluate_curve(curve, -sign * surprise_kw / 1000, plan=row["p"])
        assert (
            sign * setpoint <= capacity + TOLERANCE
        ), f"With a surprise of {surprise_kw} kW, the setpoint ({setpoint * 1000} kW) lies past the {direction} capacity: {curve}."


@pytest.mark.parametrize("direction", ["production", "consumption"])
@pytest.mark.parametrize(
    "device, load_kw",
    [
        ("curtailable", None),
        ("curtailable", 0),
        ("battery", None),
    ],
    ids=["curtailable alone", "curtailable next to a load", "battery"],
)
def test_device_at_its_breach_priced_capacity_moves_back_within_it_for_free(
    app, db, direction, device, load_kw
):
    """A device that the plan holds at its own breach-priced capacity pays no breach price for moving back within it, so it makes room for a surprise that would breach a site capacity.

    One hourly slot (powers in kW, consumption positive), with a device capacity of 4 in the given direction at a breach price of 1000 EUR/MW,
    and a site capacity of 5 in that direction at a breach price of 500 EUR/MW.
    A curtailable device without a stock (PV producing, or a load consuming, for which feeding in or consuming pays 50 EUR/MWh) is planned at its capacity of 4,
    as each kW beyond it costs more than it earns; alone on its connection, or next to an uncontrolled load (of zero).
    A battery is planned at its capacity of 4 too, in the first of two hours: empty, it charges at 10 to sell at 90 in the second hour (or, holding 10 kWh, it sells at 90 now, as feeding in pays nothing later).
    Then the uncontrolled power moves towards the site capacity by 1, 2 or 3 kW.
    Up to 1 kW, the site stays within its capacity, so the device keeps its plan;
    beyond, each kW the device moves back costs it at most 90 EUR/MWh of lost value, far less than the 500 EUR/MW the site breach would cost,
    so it moves back to hold the connection at 5 kW: to 3 and 2 kW, as a re-plan with the surprise does.
    """
    sign = 1 if direction == "consumption" else -1
    other = "production" if direction == "consumption" else "consumption"
    curtailable = device == "curtailable"
    if curtailable:
        consumption_prices = [60] if direction == "production" else [-50]
        production_prices = [50] if direction == "production" else [-60]
    else:
        # The battery charges at 10 to sell at 90 (consumption), or sells at 90 now, as feeding in pays nothing later (production).
        consumption_prices = [10, 100] if direction == "consumption" else [100, 100]
        production_prices = [5, 90] if direction == "consumption" else [90, 0]

    def plan(surprise_kw: float):
        site, battery_power, load_sensor, price_fields, end = _build_site(
            db,
            site_name=f"Breach-priced device {direction} capacity, {device}, {load_kw}, {surprise_kw}",
            consumption_prices=consumption_prices,
            production_prices=production_prices,
            load_kw=(
                None
                if load_kw is None and not surprise_kw
                else [sign * surprise_kw] + ([] if curtailable else [0])
            ),
            n_hours=1 if curtailable else 2,
        )
        if curtailable:
            power = _hourly_kw_sensor(db, site, f"{direction} device power", [])
            flex_model = {
                "sensor": power.id,
                "power-capacity": "10 kW",
                f"{other}-capacity": "0 kW",
                f"{direction}-capacity": "4 kW",
                "react": True,
            }
        else:
            power = battery_power
            flex_model = _battery_flex_model(
                battery_power,
                **{
                    "soc-at-start": (
                        "0 MWh" if direction == "consumption" else "0.01 MWh"
                    ),
                    f"{direction}-capacity": "4 kW",
                    f"{other}-capacity": "10 kW",
                },
            )
        return _compute_reaction(
            site,
            power,
            load_sensor,
            price_fields,
            end,
            site_power_capacity="100 kW",
            flex_model=[flex_model],
            flex_context_extra={
                f"{direction}-breach-price": "1000 EUR/MW",
                f"site-{direction}-capacity": "5 kW",
                f"site-{direction}-breach-price": "500 EUR/MW",
            },
        )[power.id]["data"].iloc[0]

    row = plan(0)
    assert row["p"] == pytest.approx(sign * 0.004, abs=TOLERANCE), "plan"
    curve = [[float(d), float(s)] for d, s in zip(*row["curve"])]
    for surprise_kw, expected_kw in ((1, 4), (2, 3), (3, 2)):
        setpoint = evaluate_curve(curve, sign * surprise_kw / 1000, plan=row["p"])
        assert setpoint == pytest.approx(
            sign * expected_kw / 1000, abs=TOLERANCE
        ), f"With a surprise of {surprise_kw} kW, the setpoint is {setpoint * 1000} kW: {curve}."
    # A re-plan with the largest surprise agrees.
    assert plan(3)["p"] == pytest.approx(sign * 0.002, abs=TOLERANCE), "re-plan"


@pytest.mark.parametrize("commodity", ["electricity", "gas"])
def test_a_jump_is_priced_at_the_connection_of_the_device_itself(
    app, db, no_value_after_the_schedule, commodity
):
    """With reacting devices on two commodities, what a jump to another mode costs follows from the prices and plan of the device's own commodity.

    A battery is idle or discharges 6 to 10 kW, and holds 24 kWh.
    It covers a load of 8 kW in each of the last three hours, at 60 EUR/MWh, rather than the load of 1 kW in the first hour, at 100 EUR/MWh:
    discharging at least 6 kW there would mostly be exported, at 10 EUR/MWh.
    If the load turns out 5 kW higher in the first hour, discharging 6 kW there replaces as much import, which is worth more than discharging 2 kW less in each later hour.
    An empty battery on the other commodity, which has no load, makes no difference.
    """
    site, battery, load, prices, end = _build_site(
        db,
        site_name=f"Site with a battery on {commodity} and one on another commodity",
        consumption_prices=[100, 60, 60, 60],
        production_prices="10 EUR/MWh",
        load_kw=[1, 8, 8, 8],
        n_hours=4,
    )
    other_battery = next((s for s in site.sensors if s.name == "other battery"), None)
    if other_battery is None:
        other_battery = Sensor(
            name="other battery",
            generic_asset=site,
            unit="MW",
            event_resolution=RESOLUTION,
        )
        db.session.add(other_battery)
        db.session.commit()
    other_commodity = {"electricity": "gas", "gas": "electricity"}[commodity]
    modes = [
        {"consumption-range": ["0 kW", "0 kW"]},
        {"production-range": ["6 kW", "10 kW"]},
    ]
    rules = _compute_reaction(
        site,
        battery,
        None,
        {},
        end,
        site_power_capacity=None,
        flex_model=[
            _battery_flex_model(
                sensor,
                **{
                    "commodity": name,
                    "soc-at-start": soc_at_start,
                    "soc-max": "0.03 MWh",
                    "operation-modes": modes,
                },
            )
            for sensor, name, soc_at_start in (
                (battery, commodity, "0.024 MWh"),
                (other_battery, other_commodity, "0 MWh"),
            )
        ],
        flex_context_extra={
            "commodities": [
                {
                    "commodity": commodity,
                    "site-power-capacity": "100 kW",
                    "inflexible-consumption": [{"sensor": load.id}],
                    **prices,
                },
                {
                    "commodity": other_commodity,
                    "site-power-capacity": "100 kW",
                    **prices,
                },
            ]
        },
    )
    data = rules[battery.id]["data"]
    np.testing.assert_allclose(data["p"], [0, -0.008, -0.008, -0.008], atol=TOLERANCE)
    curve = list(zip(*data["curve"].iloc[0]))
    setpoints = [evaluate_curve(curve, deviation) for deviation in (0, 0.005)]
    np.testing.assert_allclose(setpoints, [0, -0.006], atol=TOLERANCE)
