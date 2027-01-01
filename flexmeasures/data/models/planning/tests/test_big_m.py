"""Tests for the big-M values bounding the scheduler's search space."""

from __future__ import annotations

from datetime import timedelta

import numpy as np
import pandas as pd
import pytest

from flexmeasures.data.models.planning import (
    Commitment,
    FlowCommitment,
    StockCommitment,
    scheduling_problem,
)
from flexmeasures.data.models.planning.linear_optimization import device_scheduler
from flexmeasures.data.models.planning.scheduling_problem import (
    COMMITMENT_EXPRESSIONS,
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


@pytest.fixture
def no_safety_net(monkeypatch):
    """Take away the second solve under the loose Mc, so that a test tells what the derived Mc does on its own."""
    monkeypatch.setattr(
        scheduling_problem, "commitment_big_m_failure", lambda *args: None
    )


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


def test_large_committed_quantity_remains_feasible_under_a_non_convex_cost_curve(
    no_safety_net,
):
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


def test_stock_commitment_on_a_leaky_storage_remains_feasible_under_a_non_convex_cost_curve(
    no_safety_net,
):
    """Storage losses move the stock without any flow, so Mc must cover them too.

    10 units of stock lose half per step, while the device moves 0.1 at most:
    keeping the stock change at zero takes a deviation of about 9 by the last step,
    far beyond the flow limits summed over the horizon.
    """
    index = make_index()
    commitment = StockCommitment(
        name="keep the stock",
        quantity=0,
        upwards_deviation_price=-1,
        downwards_deviation_price=1,
        device=pd.Series(0, index=index),
        index=index,
    )
    device_constraints = make_device_constraints(0.1)
    device_constraints["efficiency"] = 0.5
    problem = prepare_scheduling_problem(
        device_constraints=[device_constraints],
        ems_constraints=initialize_df(COLUMNS, START, END, RESOLUTION),
        commitments=[commitment],
        initial_stock=10,
    )
    # By the end of step j, the losses alone have taken 10 * (1 - 0.5 ** j) off the stock,
    # and the device has moved it by less than 0.1 per step on top of that.
    losses = 10 * (1 - 0.5 ** np.arange(1, 5))
    deviation_bounds = commitment_deviation_bounds(problem)
    assert (deviation_bounds > losses).all()
    assert (deviation_bounds < losses + 0.1 * np.arange(1, 5)).all()

    schedule, costs, results, model = device_scheduler(
        device_constraints=[device_constraints],
        ems_constraints=initialize_df(COLUMNS, START, END, RESOLUTION),
        commitments=[commitment],
        initial_stock=10,
    )
    assert results.solver.termination_condition == "optimal"


@pytest.mark.parametrize("stock_delta", [-2, 2], ids=["soc-usage", "soc-gain"])
def test_stock_commitment_covers_stock_deltas_under_a_non_convex_cost_curve(
    stock_delta, no_safety_net
):
    """A stock delta (soc-usage or soc-gain) moves the stock without any flow, so Mc must cover it too.

    The stock delta of 2 per step dwarfs the 0.1 that the device can move,
    so the stock ends up about 8 away from where the commitment wants it.
    """
    index = make_index()
    commitment = StockCommitment(
        name="keep the stock",
        quantity=0,
        upwards_deviation_price=1,
        downwards_deviation_price=2,
        device=pd.Series(0, index=index),
        index=index,
    )
    device_constraints = make_device_constraints(0.1)
    device_constraints["stock delta"] = stock_delta
    arguments = dict(
        device_constraints=[device_constraints],
        ems_constraints=initialize_df(COLUMNS, START, END, RESOLUTION),
        commitments=[commitment],
    )
    problem = prepare_scheduling_problem(**arguments)
    np.testing.assert_allclose(
        commitment_deviation_bounds(problem), 2.1 * np.arange(1, 5)
    )

    schedule, costs, results, model = device_scheduler(**arguments)
    assert results.solver.termination_condition == "optimal"
    if stock_delta < 0:
        # Downwards deviations are paid 2 per unit, so the device discharges at full power on top of the usage:
        # the stock is 2.1, 4.2, 6.3 and 8.4 below the commitment.
        np.testing.assert_allclose(schedule[0].values, -0.1, atol=1e-6)
        assert costs == pytest.approx(-2 * 2.1 * (1 + 2 + 3 + 4))
    else:
        # Upwards deviations cost 1 per unit, so the device discharges at full power against the gain:
        # the stock is 1.9, 3.8, 5.7 and 7.6 above the commitment.
        np.testing.assert_allclose(schedule[0].values, -0.1, atol=1e-6)
        assert costs == pytest.approx(1.9 * (1 + 2 + 3 + 4))


def test_deviation_bounds_are_in_the_solver_unit_at_any_resolution(no_safety_net):
    """Mc is in the solver's internal unit (power per time step) throughout, so the same problem gets the same bound in MWh at any resolution.

    The problem: 10 MWh in a storage that a 0.5 MW device fills or empties, with 0.25 MW of soc-gain, over 2 hours,
    and a stock commitment to 40 MWh above the initial stock, under a non-convex cost curve.
    The scheduler passes stocks to ``device_scheduler`` scaled by 1 h / resolution, and flows as they are.
    """
    outcomes = {}
    for resolution in (timedelta(hours=1), timedelta(minutes=15)):
        steps_per_hour = timedelta(hours=1) / resolution
        end = START + timedelta(hours=2)
        index = initialize_df(COLUMNS, START, end, resolution).index
        device_constraints = initialize_df(COLUMNS, START, end, resolution)
        device_constraints["derivative max"] = 0.5
        device_constraints["derivative min"] = -0.5
        device_constraints["stock delta"] = 0.25
        commitment = StockCommitment(
            name="soc",
            quantity=40 * steps_per_hour,
            upwards_deviation_price=-1 / steps_per_hour,
            downwards_deviation_price=1 / steps_per_hour,
            device=pd.Series(0, index=index),
            index=index,
        )
        arguments = dict(
            device_constraints=[device_constraints],
            ems_constraints=initialize_df(COLUMNS, START, end, resolution),
            commitments=[commitment],
            initial_stock=10 * steps_per_hour,
        )
        problem = prepare_scheduling_problem(**arguments)
        bounds_in_mwh = commitment_deviation_bounds(problem) / steps_per_hour
        schedule, costs, results, model = device_scheduler(**arguments)
        assert results.solver.termination_condition == "optimal"
        # The stock is furthest from the commitment after emptying at full power: 40 MWh, and (0.5 - 0.25) MW for the hours gone by.
        hours = (np.arange(len(index)) + 1) / steps_per_hour
        np.testing.assert_allclose(bounds_in_mwh, 40 + 0.25 * hours)
        outcomes[resolution] = (bounds_in_mwh[-1], schedule[0].mean(), costs)

    hourly = outcomes[timedelta(hours=1)]
    quarter_hourly = outcomes[timedelta(minutes=15)]
    # The same bound in MWh at the end of the horizon, and the same schedule: emptying the storage, which the downwards price pays for.
    assert quarter_hourly[0] == pytest.approx(hourly[0])
    assert quarter_hourly[1] == pytest.approx(hourly[1]) == pytest.approx(-0.5)


def test_deviation_bounds_cover_the_initial_stock_in_the_solver_unit_at_any_resolution(
    no_safety_net,
):
    """The initial stock reaches ``device_scheduler`` scaled by 1 h / resolution, and Mc takes it as such.

    The problem: 10 MWh in a storage that loses half of its stock per hour, with a 0.1 MW device, over 2 hours,
    and a stock commitment to keep the stock, under a non-convex cost curve.
    The losses take 7.5 MWh in 2 hours, and the device moves 0.2 MWh at most, whatever the resolution.
    """
    for resolution in (timedelta(hours=1), timedelta(minutes=15)):
        steps_per_hour = timedelta(hours=1) / resolution
        end = START + timedelta(hours=2)
        index = initialize_df(COLUMNS, START, end, resolution).index
        device_constraints = initialize_df(COLUMNS, START, end, resolution)
        device_constraints["derivative max"] = 0.1
        device_constraints["derivative min"] = -0.1
        device_constraints["efficiency"] = 0.5 ** (1 / steps_per_hour)
        commitment = StockCommitment(
            name="keep the stock",
            quantity=0,
            upwards_deviation_price=-1,
            downwards_deviation_price=1,
            device=pd.Series(0, index=index),
            index=index,
        )
        arguments = dict(
            device_constraints=[device_constraints],
            ems_constraints=initialize_df(COLUMNS, START, end, resolution),
            commitments=[commitment],
            initial_stock=10 * steps_per_hour,
        )
        problem = prepare_scheduling_problem(**arguments)
        bound_in_mwh = commitment_deviation_bounds(problem)[-1] / steps_per_hour
        assert 7.5 < bound_in_mwh < 7.5 + 0.2
        schedule, costs, results, model = device_scheduler(**arguments)
        assert results.solver.termination_condition == "optimal"


@pytest.mark.parametrize("site_capacity", [None, 10])
def test_device_without_a_flow_limit_at_some_step_is_not_cut_off(
    site_capacity, no_safety_net
):
    """Where a device has no flow limit, its flow is free, so Mc must not hold it to the limits it has at other steps.

    The StorageScheduler always sets both flow limits, so this concerns direct callers of ``device_scheduler``.
    The device may fill 20 units of stock, at 0.5 per step, and at any power during the third step,
    and each unit of flow is rewarded.
    A site capacity bounds the flow at that step, and so the deviation;
    without one, nothing does, and the commitment at that step falls back on the loose Mc.
    """
    index = make_index()
    device_constraints = make_device_constraints(0.5)
    device_constraints["derivative min"] = 0
    device_constraints.loc[index[2], "derivative max"] = np.nan
    device_constraints["max"] = 20
    ems_constraints = initialize_df(COLUMNS, START, END, RESOLUTION)
    if site_capacity is not None:
        ems_constraints["derivative max"] = site_capacity
    commitment = FlowCommitment(
        name="energy",
        quantity=0,
        upwards_deviation_price=-1,
        downwards_deviation_price=1,
        device=pd.Series(0, index=index),
        index=index,
    )
    arguments = dict(
        device_constraints=[device_constraints],
        ems_constraints=ems_constraints,
        commitments=[commitment],
    )
    problem = prepare_scheduling_problem(**arguments)
    if site_capacity is None:
        np.testing.assert_array_equal(
            commitment_deviation_bounds(problem), [0.5, 0.5, np.inf, 0.5]
        )
        assert problem.Mc[2] == problem.loose_Mc >= 20
    else:
        np.testing.assert_allclose(
            commitment_deviation_bounds(problem), [0.5, 0.5, site_capacity, 0.5]
        )

    schedule, costs, results, model = device_scheduler(**arguments)
    assert results.solver.termination_condition == "optimal"
    if site_capacity is None:
        # The stock is filled to the brim, for which the third step has to take 18.5 at least.
        assert schedule[0].sum() == pytest.approx(20)
        assert schedule[0].iloc[2] >= 18.5 - 1e-6
    else:
        np.testing.assert_allclose(
            schedule[0].values, [0.5, 0.5, site_capacity, 0.5], atol=1e-6
        )
    assert costs == pytest.approx(-schedule[0].sum())


def test_banded_device_is_bounded_by_all_of_its_bands(no_safety_net):
    """A banded device runs within any one of its bands, so Mc must cover them all, and not just the first.

    The device is off, or runs between 2 and 3, and each unit of flow is rewarded.
    """
    index = make_index()
    device_constraints = make_device_constraints(3)
    device_constraints["derivative min"] = 0
    commitment = FlowCommitment(
        name="energy",
        quantity=0,
        upwards_deviation_price=-2,
        downwards_deviation_price=1,
        device=pd.Series(0, index=index),
        index=index,
    )
    arguments = dict(
        device_constraints=[device_constraints],
        ems_constraints=initialize_df(COLUMNS, START, END, RESOLUTION),
        commitments=[commitment],
        device_power_bands=[[(0, 0), (2, 3)]],
    )
    problem = prepare_scheduling_problem(**arguments)
    np.testing.assert_allclose(commitment_deviation_bounds(problem), 3)

    schedule, costs, results, model = device_scheduler(**arguments)
    assert results.solver.termination_condition == "optimal"
    np.testing.assert_allclose(schedule[0].values, 3, atol=1e-6)
    assert costs == pytest.approx(-2 * 3 * 4)


def test_site_limit_bounds_the_summed_flow_rather_than_each_device(no_safety_net):
    """A site limit holds the summed flow of its devices, so one device may exceed it by what the others take off.

    A consumer of up to 5 and a producer of up to 5 share a site limit of 1 in either direction.
    Each unit the consumer takes is rewarded, so it runs at 5, with the producer making up for 4 at least.
    """
    index = make_index()
    consumer = make_device_constraints(5)
    consumer["derivative min"] = 0
    producer = make_device_constraints(5)
    producer["derivative max"] = 0
    ems_constraints = initialize_df(COLUMNS, START, END, RESOLUTION)
    ems_constraints["derivative max"] = 1
    ems_constraints["derivative min"] = -1
    commitment = FlowCommitment(
        name="consumption",
        quantity=0,
        upwards_deviation_price=-2,
        downwards_deviation_price=1,
        device=pd.Series(0, index=index),
        index=index,
    )
    arguments = dict(
        device_constraints=[consumer, producer],
        ems_constraints=ems_constraints,
        commitments=[commitment],
    )
    problem = prepare_scheduling_problem(**arguments)
    np.testing.assert_allclose(commitment_deviation_bounds(problem), 5)

    schedule, costs, results, model = device_scheduler(**arguments)
    assert results.solver.termination_condition == "optimal"
    np.testing.assert_allclose(schedule[0].values, 5, atol=1e-6)
    assert (schedule[1].values <= -4 + 1e-6).all()
    assert costs == pytest.approx(-2 * 5 * 4)


def test_shares_weigh_the_flows_in_the_bounds(no_safety_net):
    """Where a share of a device's flow counts, a capacity leaves the device that much more room in its own power, and a commitment sees that share of it.

    With a quarter of a device's flow of up to 5 behind a capacity of 1, the device may run at 4, and at 5 with the help of a producer of up to 5 of which half counts.
    A commitment on the same flows with the same shares sees no more than the capacity,
    and one that sees a tenth of the first device's flow sees half of it.
    """
    index = make_index()
    ems_constraints = initialize_df(COLUMNS, START, END, RESOLUTION)
    ems_constraints["derivative max"] = 1
    ems_constraints["derivative min"] = -1
    producer = make_device_constraints(5)
    producer["derivative max"] = 0

    def commitment(name, devices, shares, reward=-2):
        return FlowCommitment(
            name=name,
            quantity=0,
            upwards_deviation_price=reward,
            downwards_deviation_price=1,
            device=pd.Series([devices] * len(index), index=index),
            device_group=pd.Series({d: name for d in devices}),
            device_share=shares,
            index=index,
        )

    def arguments(device_constraints, *commitments):
        return dict(
            device_constraints=device_constraints,
            ems_constraints=[ems_constraints],
            ems_constraint_groups=[list(range(len(device_constraints)))],
            ems_constraint_shares=[{0: 0.25, 1: 0.5}],
            commitments=list(commitments),
        )

    # Alone behind the capacity, the device has 4 of its 5 to go.
    alone = arguments([make_device_constraints(5)], commitment("all", [0], None))
    np.testing.assert_allclose(
        commitment_deviation_bounds(prepare_scheduling_problem(**alone)), 4
    )
    schedule, costs, results, model = device_scheduler(**alone)
    assert results.solver.termination_condition == "optimal"
    np.testing.assert_allclose(schedule[0].values, 4, atol=1e-6)

    together = arguments(
        [make_device_constraints(5), producer],
        commitment("behind the capacity", [0, 1], {0: 0.25, 1: 0.5}),
        commitment("a tenth", [0], {0: 0.1}, reward=-3),
    )
    bounds = commitment_deviation_bounds(prepare_scheduling_problem(**together))
    np.testing.assert_allclose(bounds, [1] * len(index) + [0.5] * len(index))
    schedule, costs, results, model = device_scheduler(**together)
    assert results.solver.termination_condition == "optimal"
    np.testing.assert_allclose(schedule[0].values, 5, atol=1e-6)
    np.testing.assert_allclose(
        0.25 * schedule[0].values + 0.5 * schedule[1].values, 1, atol=1e-6
    )
    assert costs == pytest.approx((-2 * 1 - 3 * 0.5) * len(index))


def test_the_same_devices_with_other_shares_are_another_commitment(no_safety_net):
    """Commitments on the same devices are only merged where they count the same shares of them, as otherwise they price different flows."""
    index = make_index()

    def commitment(name, share, up_price, down_price):
        return FlowCommitment(
            name=name,
            quantity=0,
            upwards_deviation_price=up_price,
            downwards_deviation_price=down_price,
            device=pd.Series(0, index=index),
            device_share={0: share},
            index=index,
        )

    # The second is not convex on its own, which is when merging it with another pays.
    _, costs, results, _ = device_scheduler(
        device_constraints=[make_device_constraints(5)],
        ems_constraints=initialize_df(COLUMNS, START, END, RESOLUTION),
        commitments=[
            commitment("expensive upwards", 0.2, 100, 0),
            commitment("rewarded downwards", 0.5, 0, 50),
        ],
    )
    assert results.solver.termination_condition == "optimal"
    assert costs == pytest.approx(-50 * 0.5 * 5 * len(index))


def test_stock_commitment_covers_the_stock_delta_slack_under_a_non_convex_cost_curve(
    no_safety_net,
):
    """A soc-usage that may be left unserved leaves the stock higher than any flow could, so Mc must cover that slack too.

    The usage of 2 per step dwarfs the 0.1 that the device can move, and leaving it unserved is cheap,
    while each unit of stock above the commitment (10 below the initial stock) is rewarded.
    So the usage is left unserved in full and the device charges: the stock is 10.1, 10.2, 10.3 and 10.4 above the commitment.
    With the usage served, it would have been 8.1 above it at most.
    """
    index = make_index()
    commitment = StockCommitment(
        name="stay above",
        quantity=-10,
        upwards_deviation_price=-1,
        downwards_deviation_price=1,
        device=pd.Series(0, index=index),
        index=index,
    )
    device_constraints = make_device_constraints(0.1)
    device_constraints["stock delta"] = -2
    device_constraints["stock delta breach price"] = 0.01
    arguments = dict(
        device_constraints=[device_constraints],
        ems_constraints=initialize_df(COLUMNS, START, END, RESOLUTION),
        commitments=[commitment],
    )
    problem = prepare_scheduling_problem(**arguments)
    np.testing.assert_allclose(
        commitment_deviation_bounds(problem), 10 + 0.1 * np.arange(1, 5)
    )

    schedule, costs, results, model = device_scheduler(**arguments)
    assert results.solver.termination_condition == "optimal"
    np.testing.assert_allclose(schedule[0].values, 0.1, atol=1e-6)
    # Rewarded for 10.1 + 10.2 + 10.3 + 10.4, less the 8 units of usage left unserved at 0.01 each (discounted slightly, as a tie-break).
    assert costs == pytest.approx(-41 + 0.08, abs=1e-3)


def all_subclasses(cls: type) -> set[type]:
    return set(cls.__subclasses__()).union(
        *(all_subclasses(subclass) for subclass in cls.__subclasses__())
    )


def test_every_commitment_class_is_covered_by_the_big_m_derivation():
    """Each commitment class constrains an expression that the derivation of Mc must know how to bound.

    A new ``Commitment`` subclass fails here until ``COMMITMENT_EXPRESSIONS`` names its expression,
    and ``commitment_deviation_bounds`` and both model builders bind that expression the same way.
    Until then, its commitments get the loose Mc (see the next test).
    """
    assert all_subclasses(Commitment) == set(COMMITMENT_EXPRESSIONS)


def test_commitment_class_that_is_not_covered_gets_the_loose_Mc(monkeypatch):
    index = make_index()
    commitment = StockCommitment(
        name="soc",
        quantity=0.5,
        upwards_deviation_price=1,
        downwards_deviation_price=-1,
        device=pd.Series(0, index=index),
        index=index,
    )
    monkeypatch.delitem(COMMITMENT_EXPRESSIONS, StockCommitment)
    problem = prepare_scheduling_problem(
        device_constraints=[make_device_constraints(0.5)],
        ems_constraints=initialize_df(COLUMNS, START, END, RESOLUTION),
        commitments=[commitment],
    )
    assert np.isinf(commitment_deviation_bounds(problem)).all()
    np.testing.assert_array_equal(problem.Mc, [problem.loose_Mc] * 4)


def solve_large_committed_quantity(**kwargs):
    """A committed quantity of 100 against a 0.5 MW device, under a non-convex cost curve: each step deviates by 100.5."""
    commitment = FlowCommitment(
        name="energy",
        quantity=-100,
        upwards_deviation_price=-1,
        downwards_deviation_price=1,
        index=make_index(),
    )
    return device_scheduler(
        device_constraints=[make_device_constraints(0.5)],
        ems_constraints=initialize_df(COLUMNS, START, END, RESOLUTION),
        commitments=[commitment],
        **kwargs,
    )


def test_no_second_solve_when_the_derived_Mc_holds(monkeypatch, caplog):
    """A deviation at its derived bound stays clear of Mc, so nothing is solved again and nothing is logged."""
    calls = []
    failure = scheduling_problem.commitment_big_m_failure
    monkeypatch.setattr(
        scheduling_problem,
        "commitment_big_m_failure",
        lambda *args: calls.append(failure(*args)) or calls[-1],
    )
    schedule, costs, results, model = solve_large_committed_quantity()
    assert results.solver.termination_condition == "optimal"
    assert costs == pytest.approx(-4 * 100.5)
    assert calls == [None]
    assert "Mc" not in caplog.text


@pytest.mark.parametrize(
    "too_tight_Mc, symptom",
    [(50, "the problem is infeasible"), (100.2, "sits at its Mc of 100.2")],
)
def test_too_tight_Mc_is_solved_again_under_the_loose_Mc(
    too_tight_Mc, symptom, monkeypatch, caplog
):
    """Should a derived Mc ever under-estimate a deviation, the schedule still comes out right, and the log tells.

    Each step needs a deviation of 100 at least (at -0.5 MW), and one of 100.5 is best (at 0.5 MW).
    An Mc of 50 makes that infeasible; an Mc of 100.2 leaves it feasible, at a worse schedule with each deviation at Mc.
    """
    monkeypatch.setattr(
        scheduling_problem,
        "commitment_big_ms",
        lambda problem: np.full(len(problem.commitment_headers), float(too_tight_Mc)),
    )
    schedule, costs, results, model = solve_large_committed_quantity()
    assert results.solver.termination_condition == "optimal"
    np.testing.assert_allclose(schedule[0].values, 0.5, atol=1e-6)
    assert costs == pytest.approx(-4 * 100.5)
    errors = [record for record in caplog.records if record.levelname == "ERROR"]
    assert len(errors) == 1
    assert symptom in errors[0].getMessage()
    assert "Solved again under the loose Mc" in errors[0].getMessage()


def test_infeasible_problem_stays_infeasible_without_blaming_Mc(caplog):
    """A problem that is infeasible under the loose Mc as well has nothing to report about Mc."""
    device_constraints = make_device_constraints(0.5)
    # The stock has to rise by 10 within the first step, at 0.5 MW.
    device_constraints["min"] = 10
    commitment = FlowCommitment(
        name="energy",
        quantity=0,
        upwards_deviation_price=-1,
        downwards_deviation_price=1,
        index=make_index(),
    )
    schedule, costs, results, model = device_scheduler(
        device_constraints=[device_constraints],
        ems_constraints=initialize_df(COLUMNS, START, END, RESOLUTION),
        commitments=[commitment],
    )
    assert "infeasible" in str(results.solver.termination_condition).lower()
    assert "Mc" not in caplog.text
