"""The response curve builder takes a device's setpoint to be linear between the breakpoints it enumerates: tests that guard that assumption.

They compare curves for random sites with a brute-force setpoint.
"""

from __future__ import annotations

import itertools

import numpy as np
import pytest

from flexmeasures.data.models.planning.storage import StorageScheduler

HARD = StorageScheduler.HARD_KINK_PRICE
TOLERANCE = 1e-6


def evaluate(curve: tuple[list[float], list[float]], deviation: float) -> float:
    """The setpoint at a deviation away from a jump: linear between breakpoints, flat beyond the ends."""
    deviations, powers = curve
    return float(np.interp(deviation, deviations, powers))


def _brute_force_setpoint(
    ranges, p, planned, kinks, device_kinks, energy_value, downstream, deviation
):
    """The best setpoint at one deviation, found without the builder's breakpoints:
    by least crossing of a hard site capacity, then least cost, then nearest the plan, over a fine grid of powers in each range plus every power that puts the connection on a kink.

    Costs are counted as :meth:`StorageScheduler._response_curve` documents them; the later devices in a chain by their least costs (see :meth:`StorageScheduler._downstream_costs`).
    """
    hard_max = min(
        (k[0] for k in kinks if k[1] >= HARD and len(k) > 2 and k[2] > 0),
        default=np.inf,
    )
    hard_min = max(
        (k[0] for k in kinks if k[1] >= HARD and len(k) > 2 and k[2] < 0),
        default=-np.inf,
    )
    connection_kinks = list(kinks)
    tilt_up = tilt_down = 0.0
    reference_price = None
    if energy_value is not None:
        slope_below, slope_above, value_up, value_down = energy_value
        reference_price = min(
            max(min(max(0.0, value_up), value_down), slope_below), slope_above
        )
        connection_kinks = [k[:2] for k in kinks if abs(k[0] - planned) > TOLERANCE] + [
            (planned, slope_above - reference_price, 1),
            (planned, reference_price - slope_below, -1),
        ]
        tilt_up, tilt_down = reference_price - value_up, reference_price - value_down
    connection_kinks = [k for k in connection_kinks if k[1] > 0]
    # A hard capacity counts by how far the connection crosses it, so not in the device's own cost (where its sentinel slope would only multiply rounding errors).
    own_kinks = [
        k for k in connection_kinks if not (k[1] >= HARD and len(k) > 2 and k[2] != 0)
    ]
    # In the later devices' least costs, it keeps them within the capacity, but leaves rounding errors of up to about 1e-5 in those costs.
    cost_margin = 1e-5 if any(k[1] >= HARD for k in connection_kinks) else 1e-9
    device_kinks = [k for k in device_kinks if k[1] > 0]
    chain, rooms = None, [(0.0, 0.0)]
    if downstream and energy_value is not None:
        chain = StorageScheduler._downstream_costs(
            downstream, planned, connection_kinks, reference_price, TOLERANCE
        )
        rooms = [
            (
                sum(lo - d["p"] for (lo, _), d in zip(combination, downstream)),
                sum(hi - d["p"] for (_, hi), d in zip(combination, downstream)),
            )
            for combination in itertools.product(*[d["ranges"] for d in downstream])
        ]
    x = deviation + planned - p
    best = None
    for lo, hi in ranges:
        positions = (
            [k[0] - x for k in connection_kinks] + [k[0] for k in device_kinks] + [p]
        )
        if chain is not None:
            positions += [b - x for f in chain for b in f.xs]
        for c, (down, up) in enumerate(rooms):
            limits = [
                limit - x
                for limit in (hard_max - down, hard_min - up)
                if np.isfinite(limit)
            ]
            grid = set(np.linspace(lo, hi, 201).tolist()) | {
                min(max(q, lo), hi) for q in positions + limits
            }
            for power in grid:
                z = x + power
                breach = max(z + down - hard_max, 0.0) + max(hard_min - (z + up), 0.0)
                cost = (
                    StorageScheduler._connection_cost(z, planned, own_kinks, TOLERANCE)
                    if chain is None
                    else chain[c](z)
                )
                cost += StorageScheduler._connection_cost(
                    power, p, device_kinks, TOLERANCE
                )
                cost += tilt_up * max(power - p, 0.0) + tilt_down * min(power - p, 0.0)
                option = (round(breach / TOLERANCE), cost, abs(power - p), power)
                if best is None or option[0] < best[0]:
                    best = option
                elif option[0] == best[0]:
                    margin = (cost_margin if chain is not None else 1e-9) * (
                        1 + abs(best[1])
                    )
                    if option[1] < best[1] - margin or (
                        abs(option[1] - best[1]) <= margin and option[2] < best[2]
                    ):
                        best = option
    return best[3]


def _random_site(rng):
    """Random ranges (with holes), plan, connection kinks (some at the plan, some hard), group kinks, values of energy and later devices."""
    edges = np.sort(rng.uniform(-10, 10, 2 * int(rng.integers(1, 4))))
    ranges = [(float(edges[i]), float(edges[i + 1])) for i in range(0, len(edges), 2)]
    mode = ranges[int(rng.integers(len(ranges)))]
    p = float(rng.choice([mode[0], mode[1], rng.uniform(*mode)]))
    planned = float(rng.uniform(-8, 8))
    kinks = []
    for _ in range(int(rng.integers(0, 5))):
        position = float(rng.choice([planned, rng.uniform(-15, 15)]))
        slope = float(rng.choice([HARD, rng.uniform(0.05, 2)]))
        side = int(rng.choice([0, 1, -1]))
        if slope == HARD:
            side = 1 if position >= planned else -1
        kinks.append((position, slope, side) if side else (position, slope))
    device_kinks = [
        (float(rng.uniform(-10, 10)), float(rng.uniform(0.05, 1)))
        for _ in range(int(rng.integers(0, 3)))
    ]
    energy_value, downstream = None, []
    if rng.random() < 0.7:
        slope_below = float(rng.uniform(0, 1))
        slope_above = slope_below + float(rng.choice([0.0, rng.uniform(0, 1)]))
        value_up = float(rng.choice([slope_above, rng.uniform(-1, 2)]))
        value_down = float(rng.choice([value_up, slope_below, rng.uniform(-1, 2)]))
        value_up, value_down = min(value_up, slope_above), max(value_down, slope_below)
        value_up, value_down = min(value_up, value_down), max(value_up, value_down)
        energy_value = (slope_below, slope_above, value_up, value_down)
        for _ in range(int(rng.integers(0, 3))):
            e = np.sort(rng.uniform(-5, 5, 2 * int(rng.integers(1, 3))))
            later_ranges = [(float(e[i]), float(e[i + 1])) for i in range(0, len(e), 2)]
            later_mode = later_ranges[int(rng.integers(len(later_ranges)))]
            later_up = float(rng.uniform(-1, 2))
            downstream.append(
                dict(
                    ranges=later_ranges,
                    p=float(
                        rng.choice(
                            [later_mode[0], later_mode[1], rng.uniform(*later_mode)]
                        )
                    ),
                    value_up=later_up,
                    value_down=float(max(later_up, rng.uniform(-1, 2))),
                    device_kinks=[],
                )
            )
    return ranges, p, planned, kinks, device_kinks, energy_value, downstream


@pytest.mark.parametrize("seed", range(30))
def test_random_curves_match_a_brute_force_setpoint(seed):
    """Property: for random sites (see :func:`_random_site`), the served curve gives the brute-force setpoint (see :func:`_brute_force_setpoint`) on a fine grid of deviations.

    That holds only if the setpoint is linear between the curve's breakpoints, which is what the builder assumes.
    """
    rng = np.random.default_rng(2000 + seed)
    site = _random_site(rng)
    ranges, p, planned, kinks, device_kinks, energy_value, downstream = site
    curve = StorageScheduler._response_curve(
        ranges,
        p,
        planned,
        kinks,
        TOLERANCE,
        device_kinks=device_kinks,
        energy_value=energy_value,
        downstream=downstream,
    )
    breakpoints = curve[0]
    for deviation in np.linspace(
        min(breakpoints[0], -25.0), max(breakpoints[-1], 25.0), 150
    ):
        if min(abs(deviation - b) for b in breakpoints) < 1e-3:
            continue
        assert evaluate(curve, deviation) == pytest.approx(
            _brute_force_setpoint(*site, deviation), abs=1e-4
        ), f"at deviation {deviation}: {site}, {curve}"
