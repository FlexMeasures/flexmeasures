"""Tests for the big-M values bounding the scheduler's search space."""

from __future__ import annotations

from datetime import timedelta

import numpy as np
import pandas as pd
import pytest

from flexmeasures.data.models.planning import FlowCommitment, StockCommitment
from flexmeasures.data.models.planning.linear_optimization import device_scheduler
from flexmeasures.data.models.planning.scheduling_problem import (
    MC_HEADROOM,
    commitment_deviation_bounds,
    prepare_scheduling_problem,
)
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
END = pd.Timestamp("2020-01-01T04:00:00")
RESOLUTION = timedelta(hours=1)


def make_device_constraints(power_capacity: float) -> pd.DataFrame:
    device_constraints = initialize_df(COLUMNS, START, END, RESOLUTION)
    device_constraints["derivative max"] = power_capacity
    device_constraints["derivative min"] = -power_capacity
    return device_constraints


def make_index() -> pd.DatetimeIndex:
    return initialize_df(COLUMNS, START, END, RESOLUTION).index


def test_deviation_bound_of_a_flow_commitment_covers_one_step_of_flow_limits_plus_the_committed_quantity():
    """A flow commitment's deviation spans at most the committed quantity plus one time step's summed flow limits."""
    commitment = FlowCommitment(
        name="energy",
        quantity=-100,
        upwards_deviation_price=1,
        downwards_deviation_price=-1,
        index=make_index(),
    )
    problem = prepare_scheduling_problem(
        device_constraints=[make_device_constraints(0.5), make_device_constraints(2)],
        ems_constraints=initialize_df(COLUMNS, START, END, RESOLUTION),
        commitments=[commitment],
    )
    assert problem.Md == 2
    # One sub-commitment per time step, each at most 0.5 + 2 above the committed quantity of -100.
    np.testing.assert_allclose(commitment_deviation_bounds(problem), [102.5] * 4)
    np.testing.assert_allclose(problem.Mc, [102.5 * (1 + MC_HEADROOM)] * 4)


def test_deviation_bound_of_a_stock_commitment_accumulates_its_own_device_flows():
    """A stock commitment's deviation accumulates the flows of its own device since the start, and no other device's."""
    index = make_index()
    commitment = StockCommitment(
        name="soc",
        quantity=0.5,
        upwards_deviation_price=1,
        downwards_deviation_price=-1,
        device=pd.Series(0, index=index),
        index=index,
    )
    problem = prepare_scheduling_problem(
        device_constraints=[make_device_constraints(0.5), make_device_constraints(2)],
        ems_constraints=initialize_df(COLUMNS, START, END, RESOLUTION),
        commitments=[commitment],
    )
    # By the end of step j, the stock of device 0 has moved by 0.5 per step at most, away from the committed 0.5.
    np.testing.assert_allclose(
        commitment_deviation_bounds(problem),
        [1 * 0.5 + 0.5, 2 * 0.5 + 0.5, 3 * 0.5 + 0.5, 4 * 0.5 + 0.5],
    )


def test_deviation_bound_of_a_stock_commitment_follows_conversion_efficiencies_and_stock_deltas():
    """A stock change passes through the derivative efficiencies and includes the stock delta, unlike a raw flow."""
    index = make_index()
    commitment = StockCommitment(
        name="soc",
        quantity=0.5,
        upwards_deviation_price=1,
        downwards_deviation_price=-1,
        device=pd.Series(0, index=index),
        index=index,
    )
    device_constraints = make_device_constraints(0.5)
    device_constraints["derivative up efficiency"] = 2
    device_constraints["derivative down efficiency"] = 0.5
    device_constraints["stock delta"] = 0.25
    problem = prepare_scheduling_problem(
        device_constraints=[device_constraints],
        ems_constraints=initialize_df(COLUMNS, START, END, RESOLUTION),
        commitments=[commitment],
    )
    # Per step, the stock moves between -0.5 / 0.5 + 0.25 = -0.75 and 0.5 * 2 + 0.25 = 1.25,
    # and the deviation is the larger distance from the committed 0.5 to either end of what that adds up to.
    np.testing.assert_allclose(
        commitment_deviation_bounds(problem),
        [
            max(abs(steps * 1.25 - 0.5), abs(steps * -0.75 - 0.5))
            for steps in (1, 2, 3, 4)
        ],
    )


def test_a_stock_commitment_does_not_loosen_the_bound_of_a_flow_commitment():
    """Each commitment gets the bound of its own expression: a horizon of accumulated flows is no concern of a flow commitment."""
    index = make_index()
    flow_commitment = FlowCommitment(
        name="energy",
        quantity=0,
        upwards_deviation_price=1,
        downwards_deviation_price=-1,
        index=index,
    )
    stock_commitment = StockCommitment(
        name="soc",
        quantity=0,
        upwards_deviation_price=1,
        downwards_deviation_price=-1,
        device=pd.Series(0, index=index),
        index=index,
    )
    problem = prepare_scheduling_problem(
        device_constraints=[make_device_constraints(2)],
        ems_constraints=initialize_df(COLUMNS, START, END, RESOLUTION),
        commitments=[flow_commitment, stock_commitment],
    )
    np.testing.assert_allclose(
        commitment_deviation_bounds(problem), [2, 2, 2, 2, 2, 4, 6, 8]
    )


def test_Mc_is_at_least_one():
    commitment = FlowCommitment(
        name="energy",
        quantity=0,
        upwards_deviation_price=1,
        downwards_deviation_price=-1,
        index=make_index(),
    )
    problem = prepare_scheduling_problem(
        device_constraints=[make_device_constraints(0.001)],
        ems_constraints=initialize_df(COLUMNS, START, END, RESOLUTION),
        commitments=[commitment],
    )
    np.testing.assert_array_equal(problem.Mc, [1] * 4)


def test_large_committed_quantity_remains_feasible_under_a_non_convex_cost_curve():
    """A committed quantity far beyond the devices' flow limits must not be cut off by Mc.

    The non-convex prices (summed upwards price below summed downwards price) activate the commitment-sign constraints,
    in which Mc caps the deviations.
    Before Mc accounted for the committed quantity, the required deviation exceeded Mc and the problem was infeasible.
    """
    commitment = FlowCommitment(
        name="energy",
        quantity=-100,
        upwards_deviation_price=-1,
        downwards_deviation_price=1,
        index=make_index(),
    )
    schedule, costs, results, model = device_scheduler(
        device_constraints=[make_device_constraints(0.5)],
        ems_constraints=initialize_df(COLUMNS, START, END, RESOLUTION),
        commitments=[commitment],
    )
    assert results.solver.termination_condition == "optimal"
    # The upwards deviation earns 1 per unit, so the device consumes at full power.
    np.testing.assert_allclose(schedule[0].values, 0.5, atol=1e-6)
    # Each of the 4 steps deviates upwards by 100.5 at price -1.
    assert costs == pytest.approx(-4 * 100.5)
