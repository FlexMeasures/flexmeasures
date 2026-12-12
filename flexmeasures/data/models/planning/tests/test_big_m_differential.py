"""Differential test of the commitment big-Ms: the derived (tight) Mc against the loose Mc.

A big-M that is too small cuts off part of the feasible region without any error,
so the derived Mc is checked against a value that is safe by being crude (see ``loose_commitment_big_m``):
over a seeded grid of problems, both must lead to the same termination condition and the same costs.
"""

from __future__ import annotations

from datetime import timedelta

import numpy as np
import pandas as pd
import pytest

from flexmeasures.data.models.planning import FlowCommitment, StockCommitment
from flexmeasures.data.models.planning import scheduling_problem
from flexmeasures.data.models.planning.linear_optimization import device_scheduler
from flexmeasures.data.models.planning.utils import initialize_df

#: Run every test in this module under both scheduler backends (see conftest).
RUN_UNDER_EACH_SOLVER = True

COLUMNS = [
    "equals",
    "max",
    "min",
    "efficiency",
    "derivative equals",
    "derivative max",
    "derivative min",
    "derivative down efficiency",
    "derivative up efficiency",
    "stock delta",
]

START = pd.Timestamp("2020-01-01T00:00:00")
N_STEPS = 8
N_PROBLEMS = 48

COMMITMENT_KINDS = ("flow", "device flow", "stock", "flow and stock")
STOCK_DELTAS = ("none", "soc-usage", "soc-gain", "soc-usage that may be left unserved")


def make_problem(seed: int) -> tuple[dict, str]:
    """Draw one scheduling problem with a non-convex cost curve, as ``device_scheduler`` arguments, and a description of it.

    The grid spans commitment types, baseloads, storage losses, stock deltas, conversion efficiencies and resolutions.
    Everything is in the solver's internal unit (power per time step), as the scheduler passes it.
    """
    rng = np.random.default_rng(seed)
    kind = COMMITMENT_KINDS[rng.integers(len(COMMITMENT_KINDS))]
    with_baseload = bool(rng.integers(2))
    storage_efficiency = float(rng.choice([1, 0.95, 0.5]))
    stock_delta = STOCK_DELTAS[rng.integers(len(STOCK_DELTAS))]
    conversion_efficiency = float(rng.choice([1, 0.8]))
    resolution = timedelta(minutes=int(rng.choice([15, 60])))
    with_capacity = bool(rng.integers(2))
    end = START + N_STEPS * resolution
    index = initialize_df(COLUMNS, START, end, resolution).index

    # A storage, whose stock bounds are relative to its initial stock.
    power = float(rng.choice([0.1, 0.5, 2]))
    initial_stock = float(rng.choice([0, 1, 10]))
    storage = initialize_df(COLUMNS, START, end, resolution)
    storage["derivative max"] = power
    storage["derivative min"] = -power
    storage["min"] = -initial_stock
    storage["max"] = 20 - initial_stock
    storage["efficiency"] = storage_efficiency
    storage["derivative up efficiency"] = conversion_efficiency
    storage["derivative down efficiency"] = conversion_efficiency
    if stock_delta.startswith("soc-usage"):
        storage["stock delta"] = -rng.uniform(0, 0.05, N_STEPS)
    elif stock_delta == "soc-gain":
        storage["stock delta"] = rng.uniform(0, 0.05, N_STEPS)
    if stock_delta.endswith("left unserved"):
        storage["stock delta breach price"] = 100
    device_constraints = [storage]

    # A one-way consumer.
    consumer = initialize_df(COLUMNS, START, end, resolution)
    consumer["derivative max"] = float(rng.choice([0.2, 1]))
    consumer["derivative min"] = 0
    device_constraints.append(consumer)

    if with_baseload:
        baseload = initialize_df(COLUMNS, START, end, resolution)
        baseload["derivative equals"] = rng.uniform(-1, 3, N_STEPS)
        device_constraints.append(baseload)

    ems_constraints = initialize_df(COLUMNS, START, end, resolution)
    if with_capacity:
        ems_constraints["derivative max"] = 5
        ems_constraints["derivative min"] = -5

    # Non-convex prices: an upwards deviation costs less than a downwards deviation pays.
    up_price = pd.Series(rng.uniform(1, 10, N_STEPS), index=index)
    down_price = up_price + rng.uniform(0.5, 5, N_STEPS)
    commitments = []
    if kind in ("flow", "flow and stock"):
        commitments.append(
            FlowCommitment(
                name="energy",
                quantity=float(rng.choice([0, -3, 50])),
                upwards_deviation_price=up_price,
                downwards_deviation_price=down_price,
                index=index,
            )
        )
    if kind == "device flow":
        commitments.append(
            FlowCommitment(
                name="device energy",
                quantity=pd.Series(rng.uniform(-1, 1, N_STEPS), index=index),
                upwards_deviation_price=up_price,
                downwards_deviation_price=down_price,
                device=pd.Series(0, index=index),
                index=index,
            )
        )
    if kind in ("stock", "flow and stock"):
        commitments.append(
            StockCommitment(
                name="stock",
                quantity=float(rng.choice([0, 2, -30])),
                upwards_deviation_price=up_price / 10,
                downwards_deviation_price=down_price / 10,
                device=pd.Series(0, index=index),
                index=index,
            )
        )
    # A convex commitment next to them, on the peak over the whole horizon.
    commitments.append(
        FlowCommitment(
            name="peak",
            quantity=1,
            upwards_deviation_price=float(rng.choice([0.5, 20])),
            downwards_deviation_price=0,
            _type="any",
            index=index,
        )
    )
    description = (
        f"{kind} commitment, {'a' if with_baseload else 'no'} baseload, storage efficiency {storage_efficiency},"
        f" stock delta: {stock_delta}; conversion efficiency {conversion_efficiency}, resolution {resolution},"
        f" {'a' if with_capacity else 'no'} site capacity, power {power}, initial stock {initial_stock}"
    )
    arguments = dict(
        device_constraints=device_constraints,
        ems_constraints=ems_constraints,
        commitments=commitments,
        initial_stock=[initial_stock] + [0] * (len(device_constraints) - 1),
    )
    return arguments, description


def solve(seed: int) -> tuple[str, float]:
    arguments, _ = make_problem(seed)
    _, costs, results, _ = device_scheduler(**arguments)
    return str(results.solver.termination_condition), costs


@pytest.mark.parametrize("seed", range(N_PROBLEMS))
def test_tight_and_loose_Mc_agree(seed, monkeypatch):
    """The derived Mc leads to the same termination condition and the same costs as the loose Mc."""
    _, description = make_problem(seed)

    # Under the derived Mc, and without the safety net that would solve again under the loose Mc.
    with monkeypatch.context() as patch:
        patch.setattr(
            scheduling_problem, "commitment_big_m_failure", lambda *args: None
        )
        tight_termination, tight_costs = solve(seed)

    # Under the loose Mc for every commitment.
    with monkeypatch.context() as patch:
        patch.setattr(
            scheduling_problem,
            "commitment_big_ms",
            lambda problem: np.full(
                len(problem.commitment_headers), problem.loose_Mc, dtype=float
            ),
        )
        loose_termination, loose_costs = solve(seed)

    assert tight_termination == loose_termination, description
    if "optimal" in tight_termination:
        assert tight_costs == pytest.approx(
            loose_costs, rel=1e-6, abs=1e-6
        ), description


def test_the_grid_is_worth_solving():
    """The grid covers each level of each dimension, in problems that are feasible, non-convex and not all trivially alike."""
    descriptions = [make_problem(seed)[1] for seed in range(N_PROBLEMS)]
    for level in (
        *(f"{kind} commitment" for kind in COMMITMENT_KINDS),
        "a baseload",
        "no baseload",
        "storage efficiency 1.0",
        "storage efficiency 0.5",
        *(f"stock delta: {stock_delta};" for stock_delta in STOCK_DELTAS),
        "conversion efficiency 0.8",
        "resolution 0:15:00",
        "resolution 1:00:00",
        "a site capacity",
        "no site capacity",
    ):
        assert any(level in description for description in descriptions), level

    outcomes = [solve(seed) for seed in range(N_PROBLEMS)]
    optimal_costs = {
        round(costs, 6) for termination, costs in outcomes if "optimal" in termination
    }
    # Most problems are feasible, and their costs differ.
    assert len(optimal_costs) > N_PROBLEMS / 2
    for seed in range(N_PROBLEMS):
        problem = scheduling_problem.prepare_scheduling_problem(**make_problem(seed)[0])
        assert not problem.convex_cost_curve
