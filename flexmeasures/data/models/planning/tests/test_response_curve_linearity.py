"""The response curve builder takes a device's setpoint to be linear between the breakpoints it enumerates: tests that guard that assumption.

The builder checks each segment, and splits one where the setpoint it serves leaves the line (see :meth:`StorageScheduler._response_curve`).
These tests drop breakpoints on purpose, to see the check recover them, and compare curves for random sites with a brute-force setpoint.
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


def assert_same_curve(curve, expected, probes):
    """Two curves give the same setpoint at each probe (away from their breakpoints, where a jump may be a hair apart)."""
    breakpoints = list(curve[0]) + list(expected[0])
    for deviation in probes:
        if min(abs(deviation - b) for b in breakpoints) < 1e-4:
            continue
        assert evaluate(curve, deviation) == pytest.approx(
            evaluate(expected, deviation), abs=10 * TOLERANCE
        ), deviation


#: Sites whose curves have breakpoints of every kind the builder enumerates:
#: where an edge, the plan or a group kink puts the connection on a kink, where a range starts to cross a hard capacity, and where two ranges' costs cross.
SITES = {
    "a battery at the price kink, in a group, between breach-priced capacities": dict(
        ranges=[(-5.0, 5.0)],
        p=-2.0,
        planned=0.0,
        kinks=[(0.0, 100.0), (2.0, 2.5e6, 1), (-1.0, 2.5e6, -1)],
        device_kinks=[(1.0, 50.0)],
        energy_value=(100.0, 200.0, 150.0, 150.0),
    ),
    "a charger with modes under a hard export limit": dict(
        ranges=[(0.0, 0.0), (1.4, 7.4), (9.0, 11.0)],
        p=0.0,
        planned=-10.0,
        kinks=[(-12.0, HARD, -1), (0.0, 0.5), (4.0, 0.2, 1)],
    ),
    "a battery in a group, before another battery in the chain": dict(
        ranges=[(-3.0, 3.0)],
        p=1.0,
        planned=2.0,
        kinks=[(0.0, 0.3), (6.0, HARD, 1)],
        device_kinks=[(2.0, 0.1)],
        energy_value=(0.1, 0.4, 0.25, 0.3),
        downstream=[
            dict(ranges=[(-2.0, 2.0)], p=0.5, value_up=0.2, value_down=0.35),
        ],
    ),
}


@pytest.mark.parametrize("drop", ["all", "every other"])
@pytest.mark.parametrize("site", SITES.values(), ids=SITES.keys())
def test_a_breakpoint_the_builder_misses_is_recovered(monkeypatch, site, drop):
    """Dropping breakpoints from the ones the builder enumerates (all but the outermost, or every other one) leaves the curve as it was.

    The check that each segment's setpoint lies on one line (at its midpoint and just inside both ends) splits a segment that holds a breakpoint, until each piece is linear.
    """
    kwargs = {
        key: value
        for key, value in site.items()
        if key not in ("ranges", "p", "planned", "kinks")
    }
    args = (site["ranges"], site["p"], site["planned"], site["kinks"], TOLERANCE)
    expected = StorageScheduler._response_curve(*args, **kwargs)
    assert len(expected[0]) > 2, "the curve has breakpoints to miss"

    enumerate_all = StorageScheduler._kink_deviations

    def missing_some(positions, values, offset):
        deviations = enumerate_all(positions, values, offset)
        # The outermost ones stay, as they set how far out the builder looks.
        kept = {deviations[0], 0.0, deviations[-1]}
        if drop == "every other":
            kept |= set(deviations[::2])
        return sorted(kept)

    monkeypatch.setattr(
        StorageScheduler, "_kink_deviations", staticmethod(missing_some)
    )
    curve = StorageScheduler._response_curve(*args, **kwargs)
    probes = np.linspace(expected[0][0] - 5, expected[0][-1] + 5, 400)
    assert_same_curve(curve, expected, probes)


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

    That holds only if the setpoint is linear between the curve's breakpoints, which is what the builder assumes and checks.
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
