"""A chain of reacting devices: series curves, a cost-ordered chain, and curves aware of the devices after them.

Each device's curve weighs the connection's cost against its own value of energy.
Walked in series with the other devices held at their plans, the first device absorbs a deviation even where a later one could absorb it for less.
These tests price each chain against the joint optimum of the same one-slot costs, found by brute force on a grid of the devices' powers:
the connection's cost (its marginal prices at the plan, and kinks beyond it), each device's value of energy, and the commitments on its groups.
"""

from __future__ import annotations

import math

import numpy as np
import pytest

from flexmeasures.data.models.planning.curve_chain import (
    ConvexPWL,
    infimal_convolution,
    sample,
)
from flexmeasures.data.models.planning.storage import StorageScheduler
from flexmeasures.data.models.planning.tests.test_response_curve import evaluate

TOL = 1e-9


def _true_cost(problem: dict, deviation: float, powers: list) -> np.ndarray:
    """The slot's cost of the devices' ``powers`` (arrays broadcast together), relative to the plan, for one deviation (MW, price per MW).

    Written independently of the scheduler: the connection costs its marginal prices at the plan, plus each kink beyond it;
    each device loses its value of energy (``value_up`` per MW it takes more, ``value_down`` per MW it takes less) and pays its group kinks.
    """
    z0 = problem["planned"]
    z = z0 + deviation
    cost = 0.0
    for device, power in zip(problem["devices"], powers):
        move = power - device["p"]
        z = z + move
        cost = (
            cost
            - device["value_up"] * np.maximum(move, 0)
            - device["value_down"] * np.minimum(move, 0)
        )
        for position, slope, side in device.get("group_kinks", ()):
            cost = cost + slope * np.maximum(side * (power - position), 0)
    cost = (
        cost
        + problem["slope_above"] * np.maximum(z - z0, 0)
        - problem["slope_below"] * np.maximum(z0 - z, 0)
    )
    for position, slope in problem["kinks"]:
        side = 1 if position > z0 else -1
        cost = cost + slope * np.maximum(side * (z - position), 0)
    return cost


def _optimum(problem: dict, deviation: float, step: float = 2.5e-5) -> float:
    """The joint optimum of the slot's cost, by brute force on a grid of the devices' powers (including their range ends and plans)."""
    axes = []
    for device in problem["devices"]:
        points = set()
        for lo, hi in device["ranges"]:
            points.update(np.arange(lo, hi, step).tolist())
            points.update({lo, hi})
        points.add(device["p"])
        axes.append(np.array(sorted(points)))
    grids = np.meshgrid(*axes, indexing="ij", sparse=True)
    return float(np.min(_true_cost(problem, deviation, grids)))


def _curve(problem: dict, k: int, downstream: bool):
    device = problem["devices"][k]
    later = []
    if downstream:
        later = [
            dict(
                ranges=d["ranges"],
                p=d["p"],
                value_up=d["value_up"],
                value_down=d["value_down"],
                device_kinks=[
                    (pos, slope, side) for pos, slope, side in d.get("group_kinks", ())
                ],
            )
            for d in problem["devices"][k + 1 :]
        ]
    return StorageScheduler._response_curve(
        device["ranges"],
        device["p"],
        problem["planned"],
        list(problem["kinks"]),
        TOL,
        device_kinks=list(device.get("group_kinks", ())),
        energy_value=(
            problem["slope_below"],
            problem["slope_above"],
            device["value_up"],
            device["value_down"],
        ),
        downstream=later,
    )


def _walk(problem: dict, deviation: float, chain: str) -> list[float]:
    """The devices' setpoints from walking their curves in series, built and ordered as ``chain`` ("series", "ordered" or "joint")."""
    n = len(problem["devices"])
    order = list(range(n))
    if chain == "ordered":
        if deviation > 0:
            order = sorted(
                order, key=lambda k: (problem["devices"][k]["value_down"], k)
            )
        else:
            order = sorted(order, key=lambda k: (-problem["devices"][k]["value_up"], k))
    if chain == "joint":
        curves = [_curve(problem, k, downstream=True) for k in range(n)]
    else:
        curves = [_curve(problem, k, downstream=False) for k in range(n)]
    setpoints = [d["p"] for d in problem["devices"]]
    residual = deviation
    for k in order:
        setpoints[k] = evaluate(curves[k], residual)
        residual += setpoints[k] - problem["devices"][k]["p"]
    return setpoints


def _regrets(problem: dict, deviation: float) -> dict[str, float]:
    best = _optimum(problem, deviation)
    regrets = {}
    for chain in ("series", "ordered", "joint"):
        setpoints = _walk(problem, deviation, chain)
        regrets[chain] = float(_true_cost(problem, deviation, setpoints)) - best
    return regrets


def test_infimal_convolution_matches_brute_force():
    """The merge of segments by slope gives ``min over u of f(z - u) + g(u)``, for an ``f`` that attains its minimum."""
    rng = np.random.default_rng(0)
    for _ in range(30):
        # A convex f on the whole line, and a convex g on a bounded interval.
        f_points = sorted(rng.uniform(-5, 5, 3).tolist())
        # Falling on the left and rising on the right, so that f attains its minimum.
        f_slopes = sorted(
            [float(rng.uniform(-3, -0.1))]
            + rng.uniform(-3, 3, 2).tolist()
            + [float(rng.uniform(0.1, 3))]
        )

        def f(x, pts=f_points, sl=f_slopes):
            value = sl[0] * x
            for pt, (s0, s1) in zip(pts, zip(sl, sl[1:])):
                value += (s1 - s0) * max(x - pt, 0)
            return value

        lo, hi = sorted(rng.uniform(-4, 4, 2).tolist())
        g_point = float(rng.uniform(lo, hi))
        g_slopes = sorted(rng.uniform(-3, 3, 2).tolist())

        def g(u, pt=g_point, sl=g_slopes):
            return sl[0] * (u - pt) + (sl[1] - sl[0]) * max(u - pt, 0)

        fp = sample(f, f_points)
        gp = sample(g, [g_point], lower=lo, upper=hi)
        h = infimal_convolution(fp, gp)
        us = np.linspace(lo, hi, 4001)
        for z in np.linspace(-8, 8, 33):
            brute = min(f(z - u) + g(u) for u in us)
            assert h(z) == pytest.approx(brute, abs=5e-3)


def test_pwl_evaluates_beyond_its_ends():
    f = ConvexPWL((0.0, 1.0), (0.0, 1.0), left_slope=-2.0, right_slope=None)
    assert f(-1.0) == pytest.approx(2.0)
    assert f(2.0) == math.inf


#: A cheap battery later in the chain, and an expensive one first: in series, the expensive one absorbs everything it can.
EXPENSIVE_FIRST = dict(
    planned=0.0,
    slope_below=0.05,
    slope_above=0.3,
    kinks=[(0.004, 1e9), (-0.005, 1e9)],
    devices=[
        dict(ranges=[(-0.005, 0.005)], p=0.0, value_up=0.06, value_down=0.25),
        dict(ranges=[(-0.005, 0.005)], p=0.0, value_up=0.2, value_down=0.1),
    ],
)

#: The cheap battery sits behind a soft feeder limit, whose breach makes it dearer than the other battery beyond 1 kW of extra discharge (yet still cheaper than importing):
#: ranked by its value alone, it goes first and breaches the feeder, where the other battery could have taken the rest for less.
FEEDER_FIRST = dict(
    planned=0.0,
    slope_below=0.05,
    slope_above=0.3,
    kinks=[],
    devices=[
        dict(
            ranges=[(-0.005, 0.005)],
            p=0.0,
            value_up=0.07,
            value_down=0.08,
            group_kinks=[(-0.001, 0.1, -1)],
        ),
        dict(ranges=[(-0.005, 0.005)], p=0.0, value_up=0.06, value_down=0.15),
    ],
)

#: A charger with a hole between off and 1.4 kW, first in the chain, and a battery: a drop in load is cheapest absorbed by the battery,
#: but the charger's value of energy ranks it first, and it can only absorb from 1.4 kW on.
CHARGER_WITH_A_HOLE = dict(
    planned=0.0,
    slope_below=0.05,
    slope_above=0.3,
    kinks=[(-0.001, 1e9)],
    devices=[
        dict(
            ranges=[(0.0, 0.0), (0.0014, 0.011)], p=0.0, value_up=0.14, value_down=0.3
        ),
        dict(ranges=[(-0.005, 0.005)], p=0.0, value_up=0.12, value_down=0.15),
    ],
)


@pytest.mark.parametrize(
    "problem, deviation, series_regrets",
    [
        (EXPENSIVE_FIRST, 0.003, True),
        (EXPENSIVE_FIRST, -0.003, True),
        (FEEDER_FIRST, 0.003, False),
        (CHARGER_WITH_A_HOLE, -0.0018, False),
    ],
)
def test_joint_curves_reach_the_chains_optimum(problem, deviation, series_regrets):
    """Curves that take the later devices into account give the joint optimum when walked in series, where series curves do not."""
    regrets = _regrets(problem, deviation)
    assert regrets["joint"] <= 1e-7
    if series_regrets:
        assert regrets["series"] > 1e-6


def test_a_cost_ordered_chain_misses_a_group_kink_that_joint_curves_see():
    """Ranked by the devices' values of energy alone, the battery behind the feeder absorbs first, and breaches it."""
    regrets = _regrets(FEEDER_FIRST, 0.003)
    assert regrets["ordered"] > 1e-6
    assert regrets["joint"] <= 1e-7


def _random_problem(rng, n_devices: int, modes: bool) -> dict:
    slope_below = float(rng.uniform(-0.1, 0.2))
    slope_above = slope_below + float(rng.uniform(0, 0.3))
    kinks = []
    if rng.uniform() < 0.7:
        kinks.append(
            (
                float(rng.uniform(0.0005, 0.006)),
                float(rng.choice([1e9, rng.uniform(0.05, 1)])),
            )
        )
    if rng.uniform() < 0.7:
        kinks.append(
            (
                -float(rng.uniform(0.0005, 0.006)),
                float(rng.choice([1e9, rng.uniform(0.05, 1)])),
            )
        )
    plan_price = float(rng.uniform(slope_below, slope_above))
    devices = []
    for k in range(n_devices):
        if modes and k == 0:
            ranges = [(0.0, 0.0), (0.0014, 0.0074), (0.009, 0.011)]
            p = float(rng.choice([0.0, 0.003, 0.01]))
        else:
            cap = float(rng.choice([0.003, 0.005, 0.008]))
            ranges = [(-cap, cap)]
            p = float(np.round(rng.uniform(-cap, cap), 4))
        # A plan that is optimal where nothing deviates: no device gains by moving alone, nor two by trading with each other,
        # so every value of taking more lies below every value of taking less (and the connection's prices bound them).
        value_up = plan_price - float(rng.uniform(0, 0.2))
        value_down = plan_price + float(rng.uniform(0, 0.2))
        device = dict(ranges=ranges, p=p, value_up=value_up, value_down=value_down)
        if rng.uniform() < 0.3:
            side = int(rng.choice([-1, 1]))
            device["group_kinks"] = [
                (
                    p + side * float(rng.uniform(0.0005, 0.003)),
                    float(rng.uniform(0.05, 1)),
                    side,
                )
            ]
        devices.append(device)
    return dict(
        planned=0.0,
        slope_below=slope_below,
        slope_above=slope_above,
        kinks=kinks,
        devices=devices,
    )


#: Regret per chain, summed over the random problems, for the spike's notes.
TOTALS: dict = {}


@pytest.mark.parametrize("modes", [False, True])
@pytest.mark.parametrize("seed", range(40))
def test_random_chains(seed, modes):
    """Random two-device chains (with a charger's modes, if ``modes``): joint curves never leave regret, and a cost-ordered chain never more than series curves without modes."""
    rng = np.random.default_rng(seed + (1000 if modes else 0))
    problem = _random_problem(rng, 2, modes)
    deviation = float(np.round(rng.uniform(-0.008, 0.008), 4))
    regrets = _regrets(problem, deviation)
    for chain, regret in regrets.items():
        TOTALS.setdefault((modes, chain), []).append(regret)
    assert regrets["joint"] <= 1e-7, regrets
