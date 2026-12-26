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
    """A device without holes, such as a battery, gets the curve of the rule the curve replaced: clip(p - excess, band), with the headroom to the nearest kinks."""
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


@pytest.mark.parametrize("planned_connection_power", [-0.004, 0.002])
def test_kinks_within_a_few_tolerances_of_the_plan_leave_no_segment_through_a_hole(
    planned_connection_power,
):
    """Kinks a few tolerances either side of the planned connection power (say, breach-priced site capacities the plan reaches up to a rounding error) put several breakpoints within the tolerance of each other.

    The curve counts those as one deviation, so the jump across the hole between idle and the minimum power each way stays a jump.
    """
    tolerance = 1e-6
    ranges = [(-0.0054, -0.0014), (0.0, 0.0), (0.0014, 0.01)]
    kinks = [
        (planned_connection_power + 0.5 * tolerance, 1.0),
        (planned_connection_power - 2 * tolerance, 1000.0),
    ]
    curve = StorageScheduler._response_curve(
        ranges,
        0.0,
        planned_connection_power,
        kinks,
        tolerance,
        energy_value=(0.25, 0.5, 0.1, 0.1),
    )
    assert_no_segment_in_a_hole(curve, ranges)


@pytest.mark.parametrize("p", [0.0014, 0.005, 0.008])
def test_a_charger_holding_a_relaxed_soc_minimum_jumps_to_idle_below_a_hard_site_capacity(
    p,
):
    """A two-way charger plans to charge, and charging less would breach a relaxed SoC minimum, so it values its planned energy far above the price.

    As the site's consumption rises towards a hard site capacity, the charger gives way down to its minimum charging power, then jumps to idle and on to its minimum discharging power.
    The costs of its ranges cross within a few tolerances of other breakpoints there, and those breakpoints count as one, so each jump stays a jump.
    """
    tolerance = 1e-6
    ranges = [(-0.0054, -0.0014), (0.0, 0.0), (0.0014, 0.01)]
    kinks = [(0.01725, HARD, 1), (-0.01725, HARD, -1)]
    curve = StorageScheduler._response_curve(
        ranges, p, p, kinks, tolerance, energy_value=(11.15, 11.15, 10.0, 5e5)
    )
    assert_no_segment_in_a_hole(curve, ranges)
    # Once the uncontrolled consumption fills the site capacity, the charger discharges.
    assert evaluate(curve, 0.01725 + 0.001) < 0
    # Wherever the charger can keep the connection within the hard capacity (idle up to it, then discharging), it does, not even a tolerance past it.
    for deviation in np.linspace(0.0158, 0.0187, 2901):
        assert deviation + evaluate(curve, deviation) <= 0.01725 + 1e-9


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
    """The rule the curve replaced: clip(p - excess, band), with the headroom to the nearest kinks it knows (the price kink and site capacities), zero on a kink."""
    high = min((k - c0 for k in known_kinks if k >= c0), default=np.inf)
    low = max((k - c0 for k in known_kinks if k <= c0), default=-np.inf)
    excess = deviation - np.clip(deviation, low, high)
    return float(np.clip(p - excess, *band))


def test_a_stepped_tariff_is_a_kink_the_curve_holds():
    """A custom commitment steps up the import price above 5 kW: the curve discharges the battery to keep the import at the step.

    The rule the curve replaced knows only the price kink and the site capacity, so it lets an import of 7 kW pass, and pays the step on 2 kW.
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

    The plan sits on the step, so the curve absorbs a deviation either way, keeping the import at 5 kW.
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


def test_scheduler_serves_a_curve_for_a_stepped_tariff_without_a_price_kink_or_site_capacity(
    app, db
):
    """The stepped tariff of :func:`test_scheduler_holds_a_stepped_tariff_from_a_custom_commitment`, with feed-in paid as much as import and no site capacity.

    Without a price kink or a site capacity, the step is the only kink the connection's cost has, and the curve holds it all the same:
    1 kW more load makes the battery charge 1 kW less, keeping the import at 5 kW, and 1 kW less load makes it charge 1 kW more.
    The step is a custom commitment, which only the curve knows about; it must not be dropped for lack of any other kink.
    """
    from flexmeasures.data.models.planning.tests.test_reaction import (
        _build_site,
        _compute_reaction,
    )

    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Response curve (stepped tariff, no price kink, no site capacity)",
        consumption_prices=[50, 60, 70, 80],
        production_prices=[50, 60, 70, 80],
        load_kw=3,
        n_hours=4,
    )
    data = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity=None,
        flex_context_extra={
            "commitments": [
                {"name": "import step", "baseline": "5 kW", "up-price": "100 EUR/MWh"}
            ]
        },
    )[battery_power.id]["data"]
    rule = data.iloc[0]
    assert rule["curve"] is not None, "the step is a kink, so the battery reacts"
    assert evaluate(rule["curve"], 0.0) == pytest.approx(0.002, abs=1e-9)
    assert evaluate(rule["curve"], 0.001) == pytest.approx(0.001, abs=1e-9)
    assert evaluate(rule["curve"], -0.001) == pytest.approx(0.003, abs=1e-9)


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
        for rule in rules:
            (group,) = rule["groups"]
            # A breach-priced feeder's curve keeps it within its range here: breaching it never pays, whichever battery comes first.
            assert _group_room(group, float(deviation))[1] == pytest.approx(
                group["range"][1], abs=1e-9
            ), (deviation, group.get("curve"))
    assert sum(_in_series_within_groups(rules, -0.005)) == pytest.approx(
        0.003, abs=1e-9
    )
    # The first battery held at its plan: the second takes the whole room.
    held = _in_series_within_groups(rules, -0.005, held=(0,))
    assert held[0] == pytest.approx(float(rules[0]["p"]), abs=1e-9)
    assert sum(held) == pytest.approx(0.003, abs=1e-9)


def _peak_commitment(net_capacity, price, sign=1, groups=None):
    """A stand-in for a peak breach commitment ("any breach") on the electricity connection."""
    from types import SimpleNamespace

    n = len(net_capacity)
    prices = pd.Series([price] * n)
    return SimpleNamespace(
        name="electricity "
        + ("any consumption breach" if sign == 1 else "any production breach"),
        quantity=pd.Series(net_capacity),
        upwards_deviation_price=prices if sign == 1 else pd.Series([0.0] * n),
        downwards_deviation_price=-prices if sign == -1 else pd.Series([0.0] * n),
        group=pd.Series(groups if groups is not None else [0] * n),
    )


@pytest.mark.parametrize(
    "net, expected",
    [
        # The first slot imports below the capacity: going beyond costs the peak price only past the 2 kW the other slots breach already.
        ([3.0, 6.0, 5.0, 6.0], [6.0, 6.0, 6.0, 6.0]),
        # The second slot sets the peak alone: moving it back saves the peak price, down to the 1 kW the third slot breaches.
        ([3.0, 6.0, 5.0, 4.0], [6.0, 5.0, 6.0, 6.0]),
        # No slot breaches: the peak price applies right from the capacity.
        ([3.0, 3.0, 3.0, 3.0], [4.0, 4.0, 4.0, 4.0]),
    ],
)
def test_the_peak_breach_is_a_kink_beyond_what_the_other_slots_breach(net, expected):
    kinks = StorageScheduler._peak_breach_kinks(
        [_peak_commitment([4.0] * 4, 2.0)], "electricity", np.array(net), 4
    )
    assert [slot for slot in kinks] == [[(position, 2.0, 1)] for position in expected]


def test_the_peak_breach_counts_per_group_of_slots_and_for_production_too():
    kinks = StorageScheduler._peak_breach_kinks(
        [_peak_commitment([-1.0] * 4, 3.0, sign=-1, groups=[0, 0, 1, 1])],
        "electricity",
        np.array([-1.5, -0.5, -0.5, -3.0]),
        4,
    )
    assert kinks == [
        [(-1.0, 3.0, -1)],
        [(-1.5, 3.0, -1)],
        [(-3.0, 3.0, -1)],
        [(-1.0, 3.0, -1)],
    ]


def test_the_peak_breach_moves_a_jump_at_a_breach_priced_limit():
    """As in the trade between a breach and crossing the price kink above, with a cheap breach (0.01) and other slots already breaching the export limit by 0.3 kW.

    Without the peak breach, the charger would jump at a breach of 0.364 kW; the peak price (1) makes every breach past 0.3 kW dear,
    so it jumps at a breach of about 0.306 kW instead.
    """
    ranges, p, planned = [(0.0, 0.0), (1.4, 7.4)], 0.0, -0.5
    kinks = [(-1.0, 0.01, -1), (0.0, 0.1)]
    peak = StorageScheduler._peak_breach_kinks(
        [_peak_commitment([-1.0, -1.0], 1.0, sign=-1)],
        "electricity",
        np.array([planned, -1.3]),
        2,
    )[0]
    assert peak == [(-1.3, 1.0, -1)]

    def jump(curve):
        deviations, _ = curve
        return [d for d0, d in zip(deviations, deviations[1:]) if abs(d - d0) <= 1e-9]

    without = StorageScheduler._response_curve(ranges, p, planned, kinks, TOLERANCE)
    with_peak = StorageScheduler._response_curve(
        ranges, p, planned, kinks + peak, TOLERANCE
    )
    assert jump(without) == pytest.approx([-(0.5 + 0.04 / 0.11)], abs=1e-6)
    assert jump(with_peak) == pytest.approx([-(0.5 + 0.34 / 1.11)], abs=1e-6)


def test_scheduler_counts_the_peak_breach_in_the_curve(app, db, monkeypatch):
    """A battery of 1 kW, empty at the start, on a site with a breach-priced import capacity of 4 kW: a 6 kW load in the second hour breaches it by 1 kW even with the battery discharging.

    In the first hour, the site imports below the capacity, and its curve sees the peak breach as a kink 1 kW beyond the capacity, where the second hour's breach ends;
    without it, the curve would see only the breach price of each slot, at the capacity.
    """
    from flexmeasures.data.models.planning.tests.test_reaction import (
        _battery_flex_model,
        _build_site,
        _compute_reaction,
    )

    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Response curve (peak breach)",
        consumption_prices=[50, 60],
        production_prices=[5, 5],
        load_kw=[1, 6],
        n_hours=2,
    )
    seen = []
    curve = StorageScheduler._response_curve

    def spy(ranges, p, planned, kinks, *args, **kwargs):
        seen.append((planned, list(kinks)))
        return curve(ranges, p, planned, kinks, *args, **kwargs)

    monkeypatch.setattr(StorageScheduler, "_response_curve", staticmethod(spy))
    _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="100 kW",
        flex_model=[
            _battery_flex_model(
                battery_power, **{"power-capacity": "1 kW", "soc-at-start": "0 MWh"}
            )
        ],
        flex_context_extra={
            "site-consumption-capacity": "4 kW",
            "site-consumption-breach-price": "1000 EUR/kW",
        },
    )
    # Compared as (position, slope): whether a kink keeps its side depends on how the curve values the battery's energy (see CURVE_DEVICE_VALUES).
    (planned, kinks), (peak_planned, peak_kinks) = seen[:2]
    assert planned == pytest.approx(0.002, abs=1e-9)
    assert [k[:2] for k in kinks if k[0] == pytest.approx(0.005, abs=1e-9)] == [
        (pytest.approx(0.005, abs=1e-9), pytest.approx(1e6))
    ]
    # In the second hour, which sets the peak alone, moving back saves the peak price down to the capacity: the peak kink lies there, below the plan.
    # It is one kink with the capacity's own, adding both prices.
    assert peak_planned == pytest.approx(0.005, abs=1e-9)
    assert [k[:2] for k in peak_kinks if k[0] == pytest.approx(0.004, abs=1e-9)] == [
        (pytest.approx(0.004, abs=1e-9), pytest.approx(2e6))
    ]


def test_kinks_at_the_same_position_are_one_kink(app, db, monkeypatch):
    """A battery on a site with a breach-priced import capacity of 7 kW (and the window's peak breach, which the flex-context adds by default), over a day of quarter-hours.

    Where no other slot breaches the capacity, the peak breach kink lies at the capacity itself, a rounding error apart.
    The curve sees the two as one kink with the sum of their slopes, so in no slot do two kinks that cost on the same side share a position.
    """
    from datetime import timedelta

    from flexmeasures.data.models.planning.tests.test_reaction import (
        WINTER_SPOT,
        _battery_flex_model,
        _build_site,
        _compute_reaction,
    )

    quarter = timedelta(minutes=15)
    hours = [h for h in range(24) for _ in range(4)]
    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Response curve (kinks at one position)",
        consumption_prices=[WINTER_SPOT[h] for h in hours],
        production_prices=[WINTER_SPOT[h] - 100 for h in hours],
        load_kw=[
            round(1.5 + 2.0 * max(0.0, np.sin(np.pi * (q / 4 - 16) / 6)), 3)
            for q in range(96)
        ],
        n_hours=96,
        resolution=quarter,
    )
    seen = []
    curve = StorageScheduler._response_curve

    def spy(ranges, p, planned, kinks, *args, **kwargs):
        seen.append(list(kinks))
        return curve(ranges, p, planned, kinks, *args, **kwargs)

    monkeypatch.setattr(StorageScheduler, "_response_curve", staticmethod(spy))
    _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity=None,
        flex_model=[
            _battery_flex_model(
                battery_power,
                **{
                    "power-capacity": "5 kW",
                    "soc-at-start": "5 kWh",
                    "soc-min": "1 kWh",
                    "soc-max": "10 kWh",
                },
            )
        ],
        flex_context_extra={
            "site-consumption-capacity": "7 kW",
            "site-production-capacity": "2 kW",
        },
        resolution=quarter,
    )
    assert seen, "the battery gets curves"
    at_the_capacity = []
    for kinks in seen:
        sided = [(k[0], k[2] if len(k) > 2 else 0) for k in kinks]
        for i, (position, side) in enumerate(sided):
            for other, other_side in sided[i + 1 :]:
                assert not (
                    side == other_side and abs(position - other) <= 1e-6
                ), f"two kinks at {position} MW: {kinks}"
        at_the_capacity += [k for k in kinks if abs(k[0] - 0.007) <= 1e-6]
    # The capacity's breach price and the peak breach price, added up.
    assert at_the_capacity
    assert all(k[1] > 1e7 for k in at_the_capacity), at_the_capacity


def test_float_noise_between_two_points_is_a_jump_not_a_segment():
    """A jump whose two points differ in deviation only by float noise (as served on the demo rig, 9 Dec 2026) reaches no setpoint in the hole."""
    from flexmeasures.data.models.planning.utils import curve_reach

    curve = [
        [2.61, 10.89],
        [4.499999999999999, 9.0],
        [4.5, 7.4],
        [6.1, 7.4],
        [12.1, 1.4],
        [12.1, 0.0],
    ]
    assert curve_reach(curve) == [[0.0, 0.0], [1.4, 7.4], [9.0, 10.89]]


@pytest.mark.parametrize(
    "ranges, p, planned, kinks",
    [
        (
            [(0.0, 0.0), (0.0014, 0.0074), (0.009, 0.01089)],
            0.0074,
            0.0066,
            [(0.0, 0.16244694264254192), (0.005, HARD)],
        ),
        (
            [(0.0, 0.0), (0.0014, 0.0074), (0.009, 0.01089)],
            0.0027591740610855213,
            0.0016,
            [(0.0, 0.036952509102842056), (-0.01, 1e6)],
        ),
        (
            [(0.0, 0.0), (0.0014, 0.0074), (0.009, 0.0105)],
            0.0074,
            -0.0069,
            [(0.0, 0.05890995615324944), (-0.01, HARD)],
        ),
    ],
)
def test_a_jump_repeats_its_deviation_exactly(ranges, p, planned, kinks):
    """In MW, as the scheduler computes them, the two points of a jump have exactly the same deviation, so the band derived from the curve keeps every hole.

    These charger cases (idle, 1.4 to 7.4 kW, or 9 to about 11 kW) gave jumps whose two deviations differed by float noise before.
    """
    from flexmeasures.data.models.planning.utils import curve_reach

    deviations, powers = StorageScheduler._response_curve(
        ranges, p, planned, kinks, TOLERANCE
    )
    assert all(
        d1 == d0 or d1 - d0 > TOLERANCE for d0, d1 in zip(deviations, deviations[1:])
    )
    for low, high in curve_reach(
        [list(point) for point in zip(deviations, powers)], tolerance=0
    ):
        assert any(lo - 1e-12 <= low and high <= hi + 1e-12 for lo, hi in ranges)


def _group_room(
    group: dict, deviation: float, with_curve: bool = True
) -> tuple[float, float]:
    """The range a client keeps a group within at a deviation of the uncontrolled power: its breach-priced range, widened as far as its curve pays to go (the curve keeps within the hard range)."""
    from flexmeasures.data.models.planning.utils import evaluate_curve

    low, high = group["range"]
    if with_curve and "curve" in group:
        move = evaluate_curve(group["curve"], deviation)
        high = max(high, move)
        low = min(low, move)
    return low, high


@pytest.mark.parametrize(
    "site_power_capacity, load_kw, gives_way, feeder_kw",
    [
        ("100 kW", [-2, 6], False, 100),
        ("1 kW", [-2, 0.5], True, 100),
        ("1 kW", [-2, 0.5], True, 4),
    ],
    ids=["breach-dearer", "breach-cheaper", "breach-cheaper-up-to-hard-capacity"],
)
def test_a_breach_priced_group_gets_a_curve_and_gives_way_only_where_that_pays(
    app, db, site_power_capacity, load_kw, gives_way, feeder_kw
):
    """A battery behind a feeder with a breach-priced 3 kW consumption limit stores the 2 kW surplus sun; 5 kW more sun comes.

    The feeder is served with its breach-priced range (1 kW up), its hard range, and a curve of how far it pays to go past the range per deviation.
    With room to export (a 100 kW connection), breaching the feeder costs more than exporting, so the curve stays within the range and the feeder holds.
    Behind a 1 kW connection, exporting more is not possible, so the curve takes the feeder past its limit, and a client following it gives way:
    capping the battery at the breach-priced range instead would push the site past its hard capacity.
    Behind a feeder with a physical capacity of 4 kW, the curve gives way only up to that capacity, though the battery could take more.
    """
    from flexmeasures.data.models.planning.tests.test_reaction import (
        _battery_flex_model,
        _build_site,
        _compute_reaction,
    )

    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name=f"Response curve (breach-priced feeder of {feeder_kw} kW, {site_power_capacity})",
        consumption_prices=[60, 50],
        production_prices=[5, 5],
        load_kw=load_kw,
        n_hours=2,
    )
    feeder = _feeder(db, site)
    data = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity=site_power_capacity,
        flex_model=[
            _battery_flex_model(
                battery_power, group={"sensor": feeder.id}, **{"soc-at-start": "0 MWh"}
            ),
            {
                "sensor": feeder.id,
                "power-capacity": f"{feeder_kw} kW",
                "consumption-capacity": "3 kW",
            },
        ],
    )[battery_power.id]["data"]
    rule = data.iloc[0]
    (group,) = rule["groups"]
    assert group["range"][1] == pytest.approx(0.003 - group["reference"], abs=1e-9)
    assert group["hard-range"][1] == pytest.approx(
        feeder_kw / 1000 - group["reference"], abs=1e-9
    )
    assert "curve" in group
    # The curve keeps within the hard range, so a client needs no more of it.
    hard_low, hard_high = group["hard-range"]
    assert all(
        hard_low - 1e-12 <= move <= hard_high + 1e-12 for _, move in group["curve"]
    )
    deviation = -0.005
    setpoint = evaluate(rule["curve"], deviation)
    _, high = _group_room(group, deviation)
    capped = min(setpoint, rule["p"] + high)
    if gives_way:
        # The feeder gives way: the battery takes the sun the connection cannot export.
        assert capped > 0.003 + 1e-6
        _, soft_high = _group_room(group, deviation, with_curve=False)
        assert min(setpoint, rule["p"] + soft_high) == pytest.approx(0.003, abs=1e-9)
        if feeder_kw < 100:
            # Up to the feeder's physical capacity, which the curve keeps within.
            assert capped == pytest.approx(feeder_kw / 1000, abs=1e-9)
    else:
        assert capped == pytest.approx(0.003, abs=1e-9)


def test_a_group_curve_has_its_kinks_exactly_where_the_chain_has_them(app, db):
    """The group curve is exact, not sampled: its kinks lie exactly where the chain's do.

    A 10 kW battery behind a feeder with a breach-priced 3 kW consumption limit stores the 2 kW surplus sun, behind a 1 kW connection (the breach-cheaper case above).
    The feeder gives way to all sun the connection cannot export, until the battery is full at a deviation of -9 kW.
    A client following the curve then keeps the site within its 1 kW export limit at every deviation the battery still has room for, also just before it is full,
    where a curve sampled on a grid cut the corner and let the site go past its hard limit.
    """
    from flexmeasures.data.models.planning.tests.test_reaction import (
        _battery_flex_model,
        _build_site,
        _compute_reaction,
    )
    from flexmeasures.data.models.planning.utils import evaluate_curve

    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Response curve (exact group curve)",
        consumption_prices=[60, 50],
        production_prices=[5, 5],
        load_kw=[-2, 0.5],
        n_hours=2,
    )
    feeder = _feeder(db, site)
    rule = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="1 kW",
        flex_model=[
            _battery_flex_model(
                battery_power,
                group={"sensor": feeder.id},
                **{"soc-at-start": "0 MWh", "power-capacity": "10 kW"},
            ),
            {
                "sensor": feeder.id,
                "power-capacity": "100 kW",
                "consumption-capacity": "3 kW",
            },
        ],
    )[battery_power.id]["data"].iloc[0]
    (group,) = rule["groups"]
    # The kinks of the chain: the battery is full at -9 kW, and the feeder starts to give way at -0.5 kW.
    deviations = [point[0] for point in group["curve"]]
    for kink in (-0.009, -0.0005):
        assert any(abs(deviation - kink) <= 1e-12 for deviation in deviations), (
            kink,
            group["curve"],
        )
    reference = float(rule["reference"])
    for deviation in np.linspace(-0.012, 0, 241):
        setpoint = evaluate(rule["curve"], deviation)
        _, high = _group_room(group, deviation)
        capped = min(setpoint, rule["p"] + high)
        site_flow = reference + deviation + capped
        if capped < 0.010 - 1e-9:
            # The battery has room left, so the site keeps within its 1 kW export limit.
            assert site_flow >= -0.001 - 1e-9, (deviation, site_flow, capped)
        # And the curve says exactly how far the feeder gives way: all the sun the connection cannot export, up to a full battery.
        expected = min(max(-deviation - 0.0005, 0.0), 0.010 - rule["p"])
        assert evaluate_curve(group["curve"], deviation) == pytest.approx(
            expected, abs=1e-9
        ), deviation


def _member_power(db, site, name: str):
    """A power sensor for one more device on the site, created once per site and name."""
    from flexmeasures.data.models.time_series import Sensor

    sensor = next((s for s in site.sensors if s.name == name), None)
    if sensor is None:
        sensor = Sensor(
            name=name,
            generic_asset=site,
            unit="MW",
            event_resolution=pd.Timedelta(hours=1),
        )
        db.session.add(sensor)
        db.session.commit()
    return sensor


def _in_series_with_group_curves(rules: list, deviation: float) -> list[float]:
    """The setpoints of devices reacting in series, as :func:`_in_series_within_groups`, with each group's range widened as far as its curve goes at the deviation."""
    plans = [float(rule["p"]) for rule in rules]
    sensors = [rule["sensor"] for rule in rules]
    running = list(plans)
    residual = deviation
    for i, rule in enumerate(rules):
        setpoint = evaluate(rule["curve"], residual)
        for group in rule["groups"]:
            others = sum(
                running[k] - plans[k]
                for k, sensor in enumerate(sensors)
                if k != i and sensor in group["members"]
            )
            low, high = _group_room(group, deviation)
            setpoint = min(
                max(setpoint, plans[i] + low - others), plans[i] + high - others
            )
        running[i] = setpoint
        residual += setpoint - plans[i]
    return running


def _members_behind_a_feeder(
    db, members: list[tuple[str, float]], site_power_capacity: str, load_kw: list
):
    """Schedule devices behind a feeder with a breach-priced 3 kW consumption limit (and a physical 100 kW), at a site with surplus sun, and return their rules in chain order.

    Each member is a battery of the given power (kW), or a charger (``"charger"``, 1.4 to 7.4 kW or idle), starting empty.
    """
    from flexmeasures.data.models.planning.tests.test_reaction import (
        _battery_flex_model,
        _build_site,
        _charger,
        _compute_reaction,
    )

    names = "+".join(f"{kind[0]}{power_kw:g}" for kind, power_kw in members)
    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name=f"Feeder members {names} ({site_power_capacity}, load {load_kw})",
        consumption_prices=[60, 50],
        production_prices=[5, 5],
        load_kw=load_kw,
        n_hours=2,
    )
    feeder = _feeder(db, site)
    sensors, flex_model = [], []
    for i, (kind, power_kw) in enumerate(members):
        sensor = (
            battery_power if i == 0 else _member_power(db, site, f"{kind} {i} power")
        )
        sensors.append(sensor)
        if kind == "charger":
            flex_model.append(_charger(sensor, group={"sensor": feeder.id}))
        else:
            flex_model.append(
                _battery_flex_model(
                    sensor,
                    group={"sensor": feeder.id},
                    **{
                        "soc-at-start": "0 MWh",
                        "power-capacity": f"{power_kw} kW",
                        "soc-max": f"{2 * power_kw / 1000} MWh",
                    },
                )
            )
    flex_model.append(
        {
            "sensor": feeder.id,
            "power-capacity": "100 kW",
            "consumption-capacity": "3 kW",
        }
    )
    computed = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity=site_power_capacity,
        flex_model=flex_model,
    )
    rules = []
    for sensor in sensors:
        rule = computed[sensor.id]["data"].iloc[0].to_dict()
        rule["sensor"] = sensor
        rules.append(rule)
    return rules


MEMBERS = {
    "two 10 kW batteries": [("battery", 10), ("battery", 10)],
    "batteries of 5, 10 and 20 kW": [("battery", 5), ("battery", 10), ("battery", 20)],
    "batteries of 20, 5 and 10 kW": [("battery", 20), ("battery", 5), ("battery", 10)],
    "a battery and a charger": [("battery", 10), ("charger", 7.4)],
    "a charger and a battery": [("charger", 7.4), ("battery", 10)],
}


@pytest.mark.parametrize("members", MEMBERS.values(), ids=MEMBERS.keys())
def test_a_group_curve_counts_every_member_where_breaching_pays(app, db, members):
    """Several devices behind a feeder with a breach-priced 3 kW consumption limit store surplus sun behind a 1 kW connection (the breach-cheaper case above, with more members).

    Breaching the feeder costs less than going past the hard export limit, so the feeder gives way to all the sun the connection cannot export,
    up to what all its members can take together, whatever their order, sizes and modes.
    A client following the curves then keeps the site within its export limit at every deviation the members still have room for,
    and towards more load the group curve changes nothing, as the feeder's range is not in the way there.
    Before the group curve counted the room the members before each member leave, it came up short by the feeder's range from the second member on.
    """
    from flexmeasures.data.models.planning.utils import evaluate_curve

    rules = _members_behind_a_feeder(db, members, "1 kW", [-2, 0.5])
    group = rules[0]["groups"][0]
    assert "curve" in group
    assert all(rule["groups"][0]["curve"] == group["curve"] for rule in rules)
    plans = [float(rule["p"]) for rule in rules]
    tops = [power_kw / 1000 for _, power_kw in members]
    room = sum(tops) - sum(plans)
    # The curve reaches what all members can take together.
    assert max(move for _, move in group["curve"]) == pytest.approx(room, abs=1e-9)
    reference = float(rules[0]["reference"])
    for deviation in np.linspace(-(room + 0.005), 0.005, 801):
        setpoints = _in_series_with_group_curves(rules, float(deviation))
        site_flow = reference + deviation + sum(setpoints)
        if sum(setpoints) < sum(tops) - 1e-9:
            # Some member has room left, so the site keeps within its 1 kW export limit.
            assert site_flow >= -0.001 - 1e-9, (deviation, site_flow, setpoints)
        if deviation >= 0:
            # Towards more load, the curve stays within the range, and the client follows the devices' curves as without it.
            assert (
                evaluate_curve(group["curve"], float(deviation))
                <= group["range"][1] + 1e-9
            )
            assert setpoints == pytest.approx(
                _in_series_within_groups(rules, float(deviation)), abs=1e-9
            )


@pytest.mark.parametrize(
    "members",
    [
        MEMBERS["two 10 kW batteries"],
        MEMBERS["batteries of 5, 10 and 20 kW"],
        MEMBERS["a battery and a charger"],
    ],
    ids=[
        "two 10 kW batteries",
        "batteries of 5, 10 and 20 kW",
        "a battery and a charger",
    ],
)
def test_a_group_curve_holds_the_group_where_breaching_does_not_pay(app, db, members):
    """The same members behind the same feeder, at a site with room to export (100 kW): exporting costs less than breaching the feeder, so the feeder holds.

    The group curve then never goes past the feeder's breach-priced range, in either direction, so counting the room each member is left does not widen it where breaching does not pay.
    """
    from flexmeasures.data.models.planning.utils import evaluate_curve

    rules = _members_behind_a_feeder(db, members, "100 kW", [-2, 6])
    (group,) = rules[0]["groups"]
    low, high = group["range"]
    for deviation in np.linspace(-0.060, 0.060, 481):
        move = (
            evaluate_curve(group["curve"], float(deviation)) if "curve" in group else 0
        )
        assert low - 1e-9 <= move <= high + 1e-9, (deviation, move, group)
        setpoints = _in_series_with_group_curves(rules, float(deviation))
        assert sum(setpoints) - sum(float(rule["p"]) for rule in rules) <= high + 1e-9


@pytest.mark.parametrize(
    "load_kw, expected_curve_kw",
    [
        (
            [-2, 2],
            [[-60.8, 15.4], [-25.4, 15.4], [-14, 4], [-4, 4], [2, -2], [60.8, -2]],
        ),
        (
            [-9, 2],
            [[-46.8, 11.4], [-18.4, 11.4], [-7, 0], [3, 0], [9, -6], [46.8, -6]],
        ),
    ],
    ids=["below the limit (the docs example)", "at the limit"],
)
def test_a_charger_and_a_battery_behind_a_feeder_give_way_together(
    app, db, load_kw, expected_curve_kw
):
    """The group curve of the docs: a charger (idle, or 1.4 to 7.4 kW) and a 10 kW battery, both empty, behind a feeder with a breach-priced 6 kW consumption limit (100 kW physical),
    at a site with a hard 10 kW export limit and surplus sun.

    With 2 kW of surplus sun, the battery stores it and the charger idles, so the feeder has 4 kW of room:
    the battery takes the first 4 kW of extra sun, the feeder then holds until the export limit binds at -14 kW,
    and then gives way kW for kW, up to what both can take together (the battery's remaining 8 kW and the charger's 7.4 kW).
    With 9 kW, the battery stores 6 kW, at the feeder's limit, which the feeder holds until the export limit binds at -7 kW.
    Either way, a client following the curves keeps the site within its export limit until both are full.
    """
    from flexmeasures.data.models.planning.tests.test_reaction import (
        _battery_flex_model,
        _build_site,
        _charger,
        _compute_reaction,
    )

    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name=f"Charger and battery behind a feeder (load {load_kw})",
        consumption_prices=[60, 50],
        production_prices=[5, 5],
        load_kw=load_kw,
        n_hours=2,
    )
    feeder = _feeder(db, site)
    charger = _member_power(db, site, "charger power")
    computed = _compute_reaction(
        site,
        battery_power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="10 kW",
        flex_model=[
            _charger(charger, group={"sensor": feeder.id}),
            _battery_flex_model(
                battery_power,
                group={"sensor": feeder.id},
                **{"soc-at-start": "0 MWh", "power-capacity": "10 kW"},
            ),
            {
                "sensor": feeder.id,
                "power-capacity": "100 kW",
                "consumption-capacity": "6 kW",
            },
        ],
    )
    rules = []
    for sensor in (charger, battery_power):
        rule = computed[sensor.id]["data"].iloc[0].to_dict()
        rule["sensor"] = sensor
        rules.append(rule)
    (group,) = rules[0]["groups"]
    np.testing.assert_allclose(
        np.array(group["curve"]) * 1000, expected_curve_kw, atol=1e-6
    )
    reference = float(rules[0]["reference"])
    for deviation in np.linspace(-0.030, 0.010, 801):
        setpoints = _in_series_with_group_curves(rules, float(deviation))
        site_flow = reference + deviation + sum(setpoints)
        if sum(setpoints) < 0.0174 - 1e-9:
            assert site_flow >= -0.010 - 1e-9, (deviation, site_flow, setpoints)


def test_an_inflexible_load_behind_a_feeder_is_served_as_its_member(app, db):
    """A 1 kW base load joins a feeder's group through its own flex-model entry, as the battery does, and is served among the feeder's members.

    The feeder then holds every device of the site, which does not make it the site's connection: the battery is still served the feeder's group.
    The group's reference counts the load's forecast, so it lies 1 kW above the reference of the same feeder without the load, the battery's plan being the same.
    """
    from sqlalchemy import select

    from flexmeasures.data.models.generic_assets import GenericAsset
    from flexmeasures.data.models.planning.tests.test_reaction import (
        _battery_flex_model,
        _build_site,
        _compute_reaction,
    )

    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Response curve (base load behind a feeder)",
        consumption_prices=[60, 50],
        production_prices=[5, 5],
        load_kw=[1, 1],
        n_hours=2,
    )
    feeder = _feeder(db, site)
    base_load = db.session.execute(
        select(GenericAsset).filter_by(name="base load", parent_asset_id=site.id)
    ).scalar_one_or_none()
    if base_load is None:
        base_load = GenericAsset(
            name="base load",
            generic_asset_type=site.generic_asset_type,
            parent_asset_id=site.id,
        )
        db.session.add(base_load)
        db.session.flush()

    def served_groups(load_in_group: bool) -> list[dict]:
        load_entry = {
            "asset": base_load.id,
            "inflexible-consumption": {"sensor": load_sensor.id},
        }
        if load_in_group:
            load_entry["group"] = {"sensor": feeder.id}
        rules = _compute_reaction(
            site,
            battery_power,
            None,
            price_fields,
            end,
            site_power_capacity="100 kW",
            flex_model=[
                _battery_flex_model(battery_power, group={"sensor": feeder.id}),
                load_entry,
                {"sensor": feeder.id, "power-capacity": "100 kW"},
            ],
        )[battery_power.id]["data"]
        groups = []
        for slot_groups in rules["groups"]:
            (group,) = slot_groups
            groups.append(group)
        return groups

    with_load, without_load = served_groups(True), served_groups(False)
    for group, alone in zip(with_load, without_load):
        assert group["group"] == alone["group"] == f"sensor:{feeder.id}"
        assert {s.id for s in group["members"]} == {battery_power.id, load_sensor.id}
        assert {s.id for s in alone["members"]} == {battery_power.id}
        assert group["reference"] - alone["reference"] == pytest.approx(0.001, abs=1e-9)
        assert group["range"][1] == pytest.approx(0.1 - group["reference"], abs=1e-9)


@pytest.mark.parametrize("noise", [-1e-14, 0, 1e-14])
@pytest.mark.parametrize(
    "jump, plan, expected",
    [
        (-9.9, None, 7.4),  # inside the curve
        (-2.5, None, 0),  # at its end
        (2.5, None, 0),  # at its start, coming from above zero
        (0, 1.4, 1.4),  # at zero deviation, planned on either side of the jump
        (0, 0, 0),
    ],
)
def test_a_rounding_error_does_not_decide_the_side_of_a_jump(
    jump, plan, expected, noise
):
    """A device earlier in the chain may move just enough to keep the deviation right at a jump, over a whole range of loads: a solar panel curtailed at the site's capacity, say."""
    from flexmeasures.data.models.planning.utils import evaluate_curve

    curve = [[-11.5, 9], [-9.9, 9], [-9.9, 7.4], [-3.9, 1.4], [-2.5, 1.4], [-2.5, 0]]
    if jump > 0:
        curve = [[-deviation, setpoint] for deviation, setpoint in curve[::-1]]
    elif jump == 0:
        curve = [[-6, 7.4], [0, 1.4], [0, 0]]
    assert evaluate_curve(curve, jump + noise, plan=plan) == expected
