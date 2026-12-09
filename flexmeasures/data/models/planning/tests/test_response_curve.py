"""The response curve of a reaction rule: a device's setpoint as a function of the deviation it sees, across any number of mode holes and kinks."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from flexmeasures.data.models.planning.storage import StorageScheduler

#: Every test runs under each solver backend (see conftest).
RUN_UNDER_EACH_SOLVER = True

HARD = StorageScheduler.HARD_KINK_PRICE
TOLERANCE = 1e-9
CHARGER = [(0.0, 0.0), (1.4, 7.4), (9.0, 11.0)]


def evaluate(curve: tuple[list[float], list[float]], deviation: float) -> float:
    """The setpoint a client takes from a curve: linear between breakpoints, flat beyond the ends; right at a jump, the power on the side of zero deviation."""
    deviations, powers = curve
    if deviation <= deviations[0]:
        return powers[0]
    if deviation > deviations[-1]:
        return powers[-1]
    for i in range(len(deviations) - 1):
        d0, d1 = deviations[i], deviations[i + 1]
        if d0 < deviation <= d1:
            if d1 - d0 <= TOLERANCE:
                continue
            if deviation == d1 and i + 2 < len(deviations) and deviations[i + 2] == d1:
                return powers[i + 2] if d1 < 0 else powers[i + 1]
            return powers[i] + (powers[i + 1] - powers[i]) * (deviation - d0) / (
                d1 - d0
            )
    return powers[-1]


def assert_curve(curve, deviations, powers):
    assert curve[0] == pytest.approx(deviations, abs=1e-6)
    assert curve[1] == pytest.approx(powers, abs=1e-6)


def assert_no_segment_in_a_hole(curve, ranges):
    deviations, powers = curve
    for (d0, p0), (d1, p1) in zip(
        zip(deviations, powers), zip(deviations[1:], powers[1:])
    ):
        if d1 - d0 <= 1e-9:
            continue  # a jump
        lo, hi = min(p0, p1), max(p0, p1)
        assert any(
            a - 1e-6 <= lo and hi <= b + 1e-6 for a, b in ranges
        ), f"segment {d0}..{d1} runs {p0}..{p1} through a hole of {ranges}"


def test_multi_hole_charger_at_a_hard_export_limit():
    """An idle charger (0, 1.4 to 7.4, or 9 to 11 kW) on a site exporting 7.5 kW, with a hard export limit at 10 kW and the price kink at 0.

    It jumps to its next mode exactly where its current mode's top stops keeping the connection within the limit, and never lets it cross.
    """
    curve = StorageScheduler._response_curve(
        CHARGER, 0.0, -7.5, [(-10.0, HARD), (0.0, 0.2)], TOLERANCE
    )
    assert_curve(
        curve,
        [-13.5, -11.5, -9.9, -9.9, -3.9, -2.5, -2.5],
        [11, 9, 9, 7.4, 1.4, 1.4, 0],
    )
    assert_no_segment_in_a_hole(curve, CHARGER)
    for deviation in np.linspace(-13.5, 5, 371):
        setpoint = evaluate(curve, deviation)
        assert -7.5 + deviation + setpoint >= -10 - 1e-6


@pytest.mark.parametrize("breach, expected_jump", [(HARD, -0.5), (0.3, -0.6)])
def test_jump_at_a_breach_priced_limit_trades_the_breach_against_crossing_the_price_kink(
    breach, expected_jump
):
    """With 0.5 kW of room to a 1 kW export limit and 0.5 kW to the price kink, a 1.4 kW step over-absorbs past the price kink.

    At a hard limit the charger jumps at the limit; at a breach-priced one it jumps where the breach costs as much as the over-absorption past the price kink:
    breach * e = 0.1 * (0.4 - e), so e = 0.1 for a breach price of 0.3.
    """
    curve = StorageScheduler._response_curve(
        [(0.0, 0.0), (1.4, 7.4)], 0.0, -0.5, [(-1.0, breach), (0.0, 0.1)], TOLERANCE
    )
    deviations, powers = curve
    jumps = [
        d
        for d0, d in zip(deviations, deviations[1:])
        for _ in [0]
        if abs(d - d0) <= 1e-9
    ]
    assert jumps == pytest.approx([expected_jump], abs=1e-6)
    assert evaluate(curve, expected_jump + 1e-3) == 0
    assert evaluate(curve, expected_jump - 1e-3) == pytest.approx(1.4)


def test_on_the_price_kink_a_hole_is_crossed_halfway():
    """On the price kink, staying and jumping cost the same halfway across the hole."""
    curve = StorageScheduler._response_curve(
        [(0.0, 0.0), (1.4, 7.4)], 0.0, 0.0, [(0.0, 0.1)], TOLERANCE
    )
    assert evaluate(curve, -0.69) == 0
    assert evaluate(curve, -0.71) == pytest.approx(1.4)
    assert evaluate(curve, -3.0) == pytest.approx(3.0)


@pytest.mark.parametrize("seed", range(40))
def test_without_holes_the_curve_is_todays_rule(seed):
    """A device without holes, such as a battery, gets the curve of today's rule: clip(p - excess, band), with the headroom to the nearest kinks."""
    rng = np.random.default_rng(seed)
    lo, hi = sorted(rng.uniform(-10, 10, 2))
    p = float(rng.uniform(lo, hi))
    c0 = float(rng.uniform(-8, 8))
    kinks = [
        (float(k), float(rng.choice([HARD, rng.uniform(0.05, 1)])))
        for k in rng.uniform(-15, 15, 3)
    ]
    kinks = [(k, inc) for k, inc in kinks if abs(k - c0) > 1e-3]
    curve = StorageScheduler._response_curve([(lo, hi)], p, c0, kinks, TOLERANCE)
    above = [k - c0 for k, _ in kinks if k > c0]
    below = [k - c0 for k, _ in kinks if k < c0]
    high = min(above, default=np.inf)
    low = max(below, default=-np.inf)
    for deviation in np.linspace(-30, 30, 241):
        excess = deviation - np.clip(deviation, low, high)
        assert evaluate(curve, deviation) == pytest.approx(
            np.clip(p - excess, lo, hi), abs=1e-6
        )


@pytest.mark.parametrize("seed", range(200))
def test_no_segment_runs_through_a_hole(seed):
    """Property: across random bands with holes, random kinks and random plans, every interpolated segment stays within one mode."""
    rng = np.random.default_rng(1000 + seed)
    edges = np.sort(rng.uniform(-12, 12, 2 * int(rng.integers(1, 4))))
    ranges = [(float(edges[i]), float(edges[i + 1])) for i in range(0, len(edges), 2)]
    mode = ranges[int(rng.integers(len(ranges)))]
    p = float(rng.choice([mode[0], mode[1], rng.uniform(*mode)]))
    c0 = float(rng.uniform(-8, 8))
    kinks = [
        (float(k), float(rng.choice([HARD, rng.uniform(0.05, 1)])))
        for k in rng.uniform(-15, 15, int(rng.integers(0, 4)))
    ]
    curve = StorageScheduler._response_curve(ranges, p, c0, kinks, TOLERANCE)
    assert_no_segment_in_a_hole(curve, ranges)
    deviations, powers = curve
    assert all(d1 >= d0 - 1e-9 for d0, d1 in zip(deviations, deviations[1:]))
    # Where the plan's own segment holds, the device keeps its plan.
    assert evaluate(curve, 0.0) == pytest.approx(p, abs=1e-6) or any(
        abs(k - c0) <= 1e-6 for k, _ in kinks
    )


@pytest.mark.parametrize(
    "site_power_capacity, flex_context_extra",
    [("12 kW", {}), ("100 kW", {"site-production-capacity": "12 kW"})],
    ids=["hard", "breach-priced"],
)
def test_scheduler_serves_the_response_curve_of_an_idle_charger_near_an_export_limit(
    app, db, site_power_capacity, flex_context_extra
):
    """The site exports 10 kW of sun, 2 kW within a 12 kW export limit; the charger (idle, or 1.4 to 7.4 kW) idles.

    Its response curve holds it idle until the connection reaches the limit, jumps to 1.4 kW there, and follows the extra sun from 3.4 kW of it,
    so the export never crosses the limit, and the margin after the jump shrinks as the extra sun grows.
    """
    from flexmeasures.data.models.planning.tests.test_reaction import (
        _build_site,
        _charger,
        _compute_reaction,
    )

    site, charger_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name=f"Response curve (idle charger near an export limit, {site_power_capacity})",
        consumption_prices="50 EUR/MWh",
        production_prices="5 EUR/MWh",
        load_kw=-10,
        n_hours=1,
    )
    data = _compute_reaction(
        site,
        charger_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity=site_power_capacity,
        flex_model=[_charger(charger_power)],
        flex_context_extra=flex_context_extra,
    )[charger_power.id]["data"]
    curve = data.iloc[0]["curve"]
    assert curve is not None
    assert_no_segment_in_a_hole(curve, [(0.0, 0.0), (0.0014, 0.0074)])
    assert evaluate(curve, -0.0019) == 0
    assert evaluate(curve, -0.0021) == pytest.approx(0.0014, abs=1e-9)
    assert evaluate(curve, -0.005) == pytest.approx(0.003, abs=1e-9)
    for deviation in np.linspace(-0.0094, 0.005, 300):
        assert -0.01 + deviation + evaluate(curve, deviation) >= -0.012 - 1e-9


@pytest.mark.parametrize("deviation", np.linspace(-18, 3, 85))
def test_in_series_each_curve_takes_only_what_the_devices_before_it_left(deviation):
    """A battery (5 kW, no holes) reacts first and the charger with holes after it, each on the residual left by the devices before it.

    Each device's curve is built on the same connection, so the charger's residual (the deviation plus the battery's move) puts it beyond the hard export limit only once the battery is at its band's end:
    nothing is absorbed twice, and the charger's jump lands where the battery's band ends.
    """
    kinks = [(-10.0, HARD), (0.0, 0.2)]
    battery = StorageScheduler._response_curve(
        [(-5.0, 5.0)], 0.0, -7.5, kinks, TOLERANCE
    )
    charger = StorageScheduler._response_curve(CHARGER, 0.0, -7.5, kinks, TOLERANCE)
    battery_move = evaluate(battery, deviation)
    charger_move = evaluate(charger, deviation + battery_move)
    beyond_room = max(0.0, -2.5 - deviation)
    if beyond_room <= 5 + 1e-9:
        assert battery_move == pytest.approx(beyond_room, abs=1e-6)
        assert charger_move == 0
    else:
        assert battery_move == pytest.approx(5)
        assert charger_move >= beyond_room - 5 - 1e-6
    if deviation >= -2.5 - 5 - 11:
        assert -7.5 + deviation + battery_move + charger_move >= -10 - 1e-6


def _total_cost(connection_power, device_power, c0, p, kinks, device_kinks=()):
    """The cost the curve minimises: the connection's kinks, and the kinks of the device's groups in its own power."""
    return StorageScheduler._connection_cost(
        connection_power, c0, kinks, TOLERANCE
    ) + StorageScheduler._connection_cost(
        device_power, p, list(device_kinks), TOLERANCE
    )


def _legacy_setpoint(p, band, c0, known_kinks, deviation):
    """The #2965 rule: clip(p - excess, band), with the headroom to the nearest kinks it knows (the price kink and site capacities), zero on a kink."""
    high = min((k - c0 for k in known_kinks if k >= c0), default=np.inf)
    low = max((k - c0 for k in known_kinks if k <= c0), default=-np.inf)
    excess = deviation - np.clip(deviation, low, high)
    return float(np.clip(p - excess, *band))


def test_a_stepped_tariff_is_a_kink_the_curve_holds():
    """A custom commitment steps up the import price above 5 kW: the curve discharges the battery to keep the import at the step.

    The #2965 rule knows only the price kink and the site capacity, so it lets an import of 7 kW pass, and pays the step on 2 kW.
    """
    price_kink, step, hard = (0.0, 0.05), (5.0, 0.1), (17.0, HARD)
    kinks = [price_kink, step, hard]
    curve = StorageScheduler._response_curve([(-5.0, 5.0)], 0.0, 3.0, kinks, TOLERANCE)
    assert evaluate(curve, 4.0) == pytest.approx(-2.0)
    assert evaluate(curve, 1.5) == 0
    legacy = _legacy_setpoint(0.0, (-5.0, 5.0), 3.0, [0.0, 17.0], 4.0)
    assert legacy == 0
    assert _total_cost(
        3.0 + 4.0 + evaluate(curve, 4.0), evaluate(curve, 4.0), 3.0, 0.0, kinks
    ) < _total_cost(3.0 + 4.0 + legacy, legacy, 3.0, 0.0, kinks)


def test_a_cheap_kink_in_front_of_a_hard_limit_moves_the_jump_forward():
    """An idle charger on a site exporting 7.5 kW, with a cheap custom kink at an export of 8 kW, and the hard limit at 10 kW.

    Jumping to 1.4 kW lands the connection between the kinks around the plan, where nothing costs extra, so the charger starts as soon as the export crosses the cheap kink,
    not only at the hard limit, as the #2965 rule (which does not know the cheap kink) would.
    """
    kinks = [(-10.0, HARD), (-8.0, 0.01), (0.0, 0.2)]
    curve = StorageScheduler._response_curve(CHARGER, 0.0, -7.5, kinks, TOLERANCE)
    assert evaluate(curve, -0.49) == 0
    assert evaluate(curve, -0.51) == pytest.approx(1.4)
    assert_no_segment_in_a_hole(curve, CHARGER)


def test_a_soft_group_limit_caps_what_the_battery_absorbs():
    """A battery behind a feeder with a soft 3 kW consumption limit, of which the feeder's other devices plan to use 2 kW, sits on the price kink.

    Under 4 kW of extra sun, the #2965 rule charges the battery 4 kW, breaching the feeder by 3 kW;
    the curve charges it 1 kW, up to the feeder's limit, and exports the rest, as the breach costs more than the export.
    """
    kinks = [(0.0, 0.2), (17.0, HARD), (-17.0, HARD)]
    device_kinks = [(1.0, 10.0)]
    curve = StorageScheduler._response_curve(
        [(-5.0, 5.0)], 0.0, 0.0, kinks, TOLERANCE, device_kinks=device_kinks
    )
    assert evaluate(curve, -4.0) == pytest.approx(1.0)
    assert evaluate(curve, -0.5) == pytest.approx(0.5)
    assert evaluate(curve, 3.0) == pytest.approx(-3.0)
    legacy = _legacy_setpoint(0.0, (-5.0, 5.0), 0.0, [0.0, 17.0, -17.0], -4.0)
    assert legacy == pytest.approx(4.0)
    assert _total_cost(
        -4.0 + evaluate(curve, -4.0),
        evaluate(curve, -4.0),
        0.0,
        0.0,
        kinks,
        device_kinks,
    ) < _total_cost(-4.0 + legacy, legacy, 0.0, 0.0, kinks, device_kinks)


def test_a_cheap_group_limit_gives_way_to_the_site():
    """Where breaching the group costs less than crossing the site's kink, the curve breaches the group: the costs are traded, not ranked."""
    curve = StorageScheduler._response_curve(
        [(-5.0, 5.0)], 0.0, 0.0, [(0.0, 0.2)], TOLERANCE, device_kinks=[(1.0, 0.1)]
    )
    assert evaluate(curve, -4.0) == pytest.approx(4.0)


def test_a_stepped_tariff_and_a_group_limit_at_once_give_a_curve_the_rule_cannot_express():
    """A battery on the price kink, with a stepped import tariff and a soft group limit on charging.

    The curve's slope is 1 up to the group limit, 0 beyond it, and 1 again once the import would cross the step: no single react share, band and headroom give that.
    """
    kinks = [(0.0, 0.2), (2.0, 0.5)]
    curve = StorageScheduler._response_curve(
        [(-5.0, 5.0)], 0.0, 0.0, kinks, TOLERANCE, device_kinks=[(-1.0, 0.3)]
    )
    assert evaluate(curve, 0.5) == pytest.approx(-0.5)
    assert evaluate(curve, 2.0) == pytest.approx(-1.0)
    assert evaluate(curve, 3.0) == pytest.approx(-1.0)
    assert evaluate(curve, 4.0) == pytest.approx(-2.0)


def _feeder(db, site):
    """A power sensor for a feeder group on the site, created once per site."""
    from flexmeasures.data.models.time_series import Sensor

    feeder = next((s for s in site.sensors if s.name == "feeder"), None)
    if feeder is None:
        feeder = Sensor(
            name="feeder",
            generic_asset=site,
            unit="MW",
            event_resolution=pd.Timedelta(hours=1),
        )
        db.session.add(feeder)
        db.session.commit()
    return feeder


@pytest.mark.parametrize(
    "feeder_model",
    [
        {"power-capacity": "3 kW"},
        {"power-capacity": "100 kW", "consumption-capacity": "3 kW"},
    ],
    ids=["hard", "soft"],
)
def test_scheduler_caps_the_curve_at_a_feeder_limit(app, db, feeder_model):
    """A 10 kW battery behind a feeder limited to 3 kW, starting empty, stores 2 kW of surplus sun for the larger load of the next hour, on the price kink.

    More sun is worth storing too, as it saves importing in the next hour (charging from the grid now is dearer than importing then).
    Its band is the battery's own 10 kW either way, but its curve stops at the feeder's 3 kW:
    under 5 kW more sun it charges 3 kW and exports the rest, rather than charging 7 kW through a 3 kW feeder.
    A soft feeder limit gives way only where holding it would cost more, here at the site's hard export capacity.
    """
    from flexmeasures.data.models.planning.tests.test_reaction import (
        _battery_flex_model,
        _build_site,
        _compute_reaction,
    )
    from flexmeasures.data.models.planning.utils import curve_reach

    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Response curve (battery behind a feeder)",
        consumption_prices=[60, 50],
        production_prices=[5, 5],
        load_kw=[-2, 6],
        n_hours=2,
    )
    feeder = _feeder(db, site)
    data = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="100 kW",
        flex_model=[
            _battery_flex_model(
                battery_power, group={"sensor": feeder.id}, **{"soc-at-start": "0 MWh"}
            ),
            {"sensor": feeder.id, **feeder_model},
        ],
    )[battery_power.id]["data"]
    rule = data.iloc[0]
    assert rule["band"][-1][1] == pytest.approx(0.01)
    curve = [list(point) for point in zip(*rule["curve"])]
    assert evaluate(rule["curve"], 0.0) == pytest.approx(0.002, abs=1e-9)
    # The curve leaves the feeder to the client, which caps the battery at the feeder's range, served as the battery's group.
    assert curve_reach(curve)[-1][1] == pytest.approx(0.01, abs=1e-9)
    (group,) = rule["groups"]
    assert group["reference"] == pytest.approx(0.002, abs=1e-9)
    assert group["range"][1] == pytest.approx(0.001, abs=1e-9)
    capped = min(evaluate(rule["curve"], -0.005), rule["p"] + group["range"][1])
    assert capped == pytest.approx(0.003, abs=1e-9)


def test_scheduler_holds_a_stepped_tariff_from_a_custom_commitment(app, db):
    """A custom commitment raises the import price above 5 kW; the site imports 3 kW and the battery charges up to the step, as later hours cost more.

    The plan sits on the step, so the curve absorbs a deviation either way, keeping the import at 5 kW;
    the #2965 rule does not know the step, and lets more load pass (its headroom on that side is above zero).
    """
    from flexmeasures.data.models.planning.tests.test_reaction import (
        _build_site,
        _compute_reaction,
    )

    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Response curve (stepped tariff)",
        consumption_prices=[50, 60, 70, 80],
        production_prices=[5, 5, 5, 5],
        load_kw=3,
        n_hours=4,
    )
    data = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="100 kW",
        flex_context_extra={
            "commitments": [
                {"name": "import step", "baseline": "5 kW", "up-price": "100 EUR/MWh"}
            ]
        },
    )[battery_power.id]["data"]
    rule = data.iloc[0]
    assert evaluate(rule["curve"], 0.0) == pytest.approx(0.002, abs=1e-9)
    assert evaluate(rule["curve"], 0.001) == pytest.approx(0.001, abs=1e-9)
    assert evaluate(rule["curve"], -0.001) == pytest.approx(0.003, abs=1e-9)
    assert rule["headroom"][1] > 0


def test_a_device_without_a_stock_does_not_move_back_within_a_capacity():
    """A PV panel producing 3 kW on a site at its 12 kW import capacity: a drop in load moves the connection back within it.

    Curtailing the panel to fill the import back up stores nothing for later, so with the capacity costing only beyond it, the panel keeps producing;
    as a two-sided kink, it would be curtailed.
    A rise in load, beyond the capacity, it cannot absorb either: it produces all it can already.
    """
    one_sided = StorageScheduler._response_curve(
        [(-3.0, 0.0)], -3.0, 12.0, [(12.0, HARD, 1), (0.0, 0.1)], TOLERANCE
    )
    two_sided = StorageScheduler._response_curve(
        [(-3.0, 0.0)], -3.0, 12.0, [(12.0, HARD), (0.0, 0.1)], TOLERANCE
    )
    assert evaluate(one_sided, -2.0) == pytest.approx(-3.0)
    assert evaluate(two_sided, -2.0) == pytest.approx(-1.0)
    assert evaluate(one_sided, 2.0) == pytest.approx(-3.0)


def test_scheduler_curtails_no_pv_to_fill_an_import_capacity_but_charges_the_battery(
    app, db
):
    """A battery charges up to a 4 kW import capacity in a cheap hour, for a dear one with a large load, with 3 kW of sun on a PV panel that reacts too.

    When the load drops by 2 kW, the battery (with a stock) charges 2 kW more, as the plan values that energy beyond the price it pays;
    the panel (without one) keeps producing, as curtailing it would only import more.
    """
    from flexmeasures.data.models.planning.tests.test_reaction import (
        _battery_flex_model,
        _build_site,
        _compute_reaction,
    )
    from flexmeasures.data.models.time_series import Sensor

    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Response curve (PV and battery at an import capacity, dear evening)",
        consumption_prices=[10, 100],
        production_prices=[5, 5],
        load_kw=[1, 12],
        n_hours=2,
    )
    pv = next((s for s in site.sensors if s.name == "pv power"), None)
    if pv is None:
        pv = Sensor(
            name="pv power",
            generic_asset=site,
            unit="MW",
            event_resolution=pd.Timedelta(hours=1),
        )
        db.session.add(pv)
        db.session.commit()
    rules = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="4 kW",
        flex_model=[
            _battery_flex_model(battery_power, **{"soc-at-start": "0 MWh"}),
            {
                "sensor": pv.id,
                "consumption-capacity": "0 kW",
                "production-capacity": "3 kW",
                "power-capacity": "3 kW",
                "react": True,
            },
        ],
    )
    battery = rules[battery_power.id]["data"].iloc[0]
    panel = rules[pv.id]["data"].iloc[0]
    assert evaluate(panel["curve"], 0.0) == pytest.approx(-0.003, abs=1e-9)
    assert evaluate(battery["curve"], 0.0) == pytest.approx(0.006, abs=1e-9)
    assert evaluate(panel["curve"], -0.002) == pytest.approx(-0.003, abs=1e-9)
    assert evaluate(battery["curve"], -0.002) == pytest.approx(0.008, abs=1e-9)


def _second_battery(db, site):
    """A second battery power sensor on the site, created once per site."""
    from flexmeasures.data.models.time_series import Sensor

    sensor = next((s for s in site.sensors if s.name == "battery 2 power"), None)
    if sensor is None:
        sensor = Sensor(
            name="battery 2 power",
            generic_asset=site,
            unit="MW",
            event_resolution=pd.Timedelta(hours=1),
        )
        db.session.add(sensor)
        db.session.commit()
    return sensor


def _in_series_within_groups(
    rules: list, deviation: float, held: tuple[int, ...] = ()
) -> list[float]:
    """The setpoints of devices reacting in series, each capped by the client to keep its groups within their ranges.

    Each device is given the deviation plus what the devices before it moved, takes its curve's value there,
    and is capped so that each of its groups' flow, given what the group's other members run (the devices before it at their setpoints, the others at their plans), stays within ``reference + range``.
    A device in ``held`` keeps its plan, as when its mode policy holds it.
    """
    plans = [float(rule["p"]) for rule in rules]
    sensors = [rule["sensor"] for rule in rules]
    running = list(plans)
    residual = deviation
    for i, rule in enumerate(rules):
        setpoint = plans[i] if i in held else evaluate(rule["curve"], residual)
        for group in rule["groups"]:
            others = sum(
                running[k] - plans[k]
                for k, sensor in enumerate(sensors)
                if k != i and sensor in group["members"]
            )
            low, high = group["range"]
            setpoint = min(
                max(setpoint, plans[i] + low - others), plans[i] + high - others
            )
        running[i] = setpoint
        residual += setpoint - plans[i]
    return running


@pytest.mark.parametrize(
    "feeder_model",
    [
        {"power-capacity": "3 kW"},
        {"power-capacity": "100 kW", "consumption-capacity": "3 kW"},
    ],
    ids=["hard", "soft"],
)
def test_each_device_gets_its_groups_reference_and_range(app, db, feeder_model):
    """Two batteries behind one 3 kW feeder store 2 kW of surplus sun between them; 5 kW more sun must not push 6 kW through the feeder.

    Each battery's reaction rule serves the feeder as a group, with its own reference (the 2 kW the two plan) and range (1 kW up),
    and its curve leaves the feeder out: the client keeps the feeder within its range from what the two actually do.
    Reacting in series, the two then fill the feeder and no more;
    and where the first is held at its plan, the second takes the room the first leaves, which a split of the room among them would not give it.
    """
    from flexmeasures.data.models.planning.tests.test_reaction import (
        _battery_flex_model,
        _build_site,
        _compute_reaction,
    )

    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Response curve (two batteries behind a feeder, groups served)",
        consumption_prices="50 EUR/MWh",
        production_prices="5 EUR/MWh",
        load_kw=[-2, 2],
        n_hours=2,
    )
    feeder = _feeder(db, site)
    battery_2 = _second_battery(db, site)
    computed = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="100 kW",
        flex_model=[
            _battery_flex_model(
                battery_power, group={"sensor": feeder.id}, **{"soc-at-start": "0 MWh"}
            ),
            _battery_flex_model(
                battery_2, group={"sensor": feeder.id}, **{"soc-at-start": "0 MWh"}
            ),
            {"sensor": feeder.id, **feeder_model},
        ],
    )
    rules = []
    for sensor in (battery_power, battery_2):
        rule = computed[sensor.id]["data"].iloc[0].to_dict()
        rule["sensor"] = sensor
        rules.append(rule)
    for rule in rules:
        (group,) = rule["groups"]
        assert group["group"] == f"sensor:{feeder.id}"
        assert set(group["members"]) == {battery_power, battery_2}
        assert group["reference"] == pytest.approx(0.002, abs=1e-9)
        assert group["range"][1] == pytest.approx(0.001, abs=1e-9)
        # The curve leaves the feeder to the client: the battery's curve reaches its own 10 kW.
        assert max(rule["curve"][1]) == pytest.approx(0.01, abs=1e-9)
    for deviation in np.linspace(-0.02, 0.0, 41):
        setpoints = _in_series_within_groups(rules, float(deviation))
        assert sum(setpoints) <= 0.003 + 1e-9, (deviation, setpoints)
    assert sum(_in_series_within_groups(rules, -0.005)) == pytest.approx(
        0.003, abs=1e-9
    )
    # The first battery held at its plan: the second takes the whole room.
    held = _in_series_within_groups(rules, -0.005, held=(0,))
    assert held[0] == pytest.approx(float(rules[0]["p"]), abs=1e-9)
    assert sum(held) == pytest.approx(0.003, abs=1e-9)
