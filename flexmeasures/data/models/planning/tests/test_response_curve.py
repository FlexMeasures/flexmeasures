"""The response curve of a reaction rule: a device's setpoint as a function of the deviation it sees, across any number of mode holes and kinks."""

from __future__ import annotations

import numpy as np
import pytest

from flexmeasures.data.models.planning.storage import StorageScheduler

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
    curve = data.iloc[0]["response"]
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
