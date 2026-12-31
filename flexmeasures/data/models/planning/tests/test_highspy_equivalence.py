"""Equivalence tests for the direct highspy scheduling backend.

Each scenario is run through ``device_scheduler`` twice:
once with the Pyomo path (``appsi_highs``) and once with the direct HiGHS path (``highspy``),
and the resulting schedules, costs and termination handling are compared.

If one of these tests fails after a change to the model in ``linear_optimization.device_scheduler``,
the twin model in ``highspy_optimization.device_scheduler_highspy`` probably needs the same change
(see the note in that module's docstring).
"""

from __future__ import annotations

import inspect
from datetime import timedelta

import numpy as np
import pandas as pd
import pytest

from flexmeasures.data.models.planning import FlowCommitment, StockCommitment
from flexmeasures.data.models.planning import linear_optimization
from flexmeasures.data.models.planning.highspy_optimization import (
    device_scheduler_highspy,
)
from flexmeasures.data.models.planning.linear_optimization import device_scheduler
from flexmeasures.data.models.planning.scheduling_problem import PowerBand
from flexmeasures.data.models.planning.utils import initialize_df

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
END = pd.Timestamp("2020-01-02T00:00:00")
RESOLUTION = timedelta(hours=1)


def make_index():
    return initialize_df(COLUMNS, START, END, RESOLUTION).index


def make_prices(index) -> pd.Series:
    """A day of varying prices (deterministic, with a unique optimum in mind)."""
    rng = np.random.default_rng(42)
    return pd.Series(
        50
        + 40 * np.sin(np.arange(len(index)) / len(index) * 2 * np.pi)
        + rng.normal(0, 5, len(index)),
        index=index,
    )


def make_battery_constraints(
    soc_at_start: float = 0.5,
    soc_max: float = 1.0,
    soc_min: float = 0.0,
    power_capacity: float = 0.5,
    roundtrip_efficiency: float = 0.9,
    storage_efficiency: float | None = None,
) -> pd.DataFrame:
    device_constraints = initialize_df(COLUMNS, START, END, RESOLUTION)
    device_constraints["max"] = soc_max - soc_at_start
    device_constraints["min"] = soc_min - soc_at_start
    device_constraints["derivative max"] = power_capacity
    device_constraints["derivative min"] = -power_capacity
    device_constraints["derivative up efficiency"] = np.sqrt(roundtrip_efficiency)
    device_constraints["derivative down efficiency"] = 1 / np.sqrt(roundtrip_efficiency)
    if storage_efficiency is not None:
        device_constraints["efficiency"] = storage_efficiency
    return device_constraints


def make_energy_commitment(index, prices, devices=0) -> FlowCommitment:
    return FlowCommitment(
        name="energy",
        quantity=0,
        upwards_deviation_price=prices,
        downwards_deviation_price=prices,
        index=index,
        device=(
            pd.Series([devices] * len(index), index=index)
            if isinstance(devices, list)
            else pd.Series(devices, index=index)
        ),
    )


def scenario_battery_with_prices():
    """A battery trading against day-ahead prices."""
    index = make_index()
    prices = make_prices(index)
    return dict(
        device_constraints=[make_battery_constraints()],
        ems_constraints=initialize_df(COLUMNS, START, END, RESOLUTION),
        commitments=[make_energy_commitment(index, prices)],
        initial_stock=0.5,
    )


def scenario_stock_delta_outrunning_the_battery():
    """A battery whose stock delta outruns its power capacity in both directions, with a stock delta breach price.

    Hours of heavy usage (0.8 MW against 0.5 MW of charging) alternate with hours of heavy gain,
    so the slack is needed both to leave usage unserved and to leave gain unabsorbed.
    Also exercises storage efficiency, since the slack enters the stock recursion before losses.
    """
    index = make_index()
    prices = make_prices(index)
    device_constraints = make_battery_constraints(storage_efficiency=0.99)
    device_constraints["stock delta"] = [
        -0.8 if (j // 6) % 2 == 0 else 0.8 for j in range(len(index))
    ]
    device_constraints["stock delta breach price"] = 1e4
    return dict(
        device_constraints=[device_constraints],
        ems_constraints=initialize_df(COLUMNS, START, END, RESOLUTION),
        commitments=[make_energy_commitment(index, prices)],
        initial_stock=0.5,
    )


def scenario_battery_with_soc_targets():
    """A battery with a state of charge target halfway the schedule.

    Also exercises storage efficiency (losses over time) and a stock delta
    (a predefined usage profile).
    """
    index = make_index()
    prices = make_prices(index)
    device_constraints = make_battery_constraints(storage_efficiency=0.999)
    device_constraints.loc[index[12], "equals"] = 0.4  # stock target (as delta)
    device_constraints["stock delta"] = -0.01  # constant usage
    return dict(
        device_constraints=[device_constraints],
        ems_constraints=initialize_df(COLUMNS, START, END, RESOLUTION),
        commitments=[make_energy_commitment(index, prices)],
        initial_stock=0.5,
    )


def scenario_battery_with_site_capacity_and_breach_prices():
    """A battery behind a tight site capacity, with soft capacity contracts.

    Uses the same commitment structure as the StorageScheduler: an energy
    commitment, "any breach" and "all breaches" capacity commitments (both
    directions), and consumption/production peak commitments.
    """
    index = make_index()
    prices = make_prices(index)
    ems_constraints = initialize_df(COLUMNS, START, END, RESOLUTION)
    ems_constraints["derivative max"] = 0.6
    ems_constraints["derivative min"] = -0.6
    device = pd.Series(0, index=index)
    commitments = [
        make_energy_commitment(index, prices),
        FlowCommitment(
            name="any consumption breach",
            quantity=0.3,
            upwards_deviation_price=200,
            _type="any",
            index=index,
            device=device,
        ),
        FlowCommitment(
            name="all consumption breaches",
            quantity=0.3,
            upwards_deviation_price=10,
            index=index,
            device=device,
        ),
        FlowCommitment(
            name="any production breach",
            quantity=-0.3,
            downwards_deviation_price=-200,
            _type="any",
            index=index,
            device=device,
        ),
        FlowCommitment(
            name="all production breaches",
            quantity=-0.3,
            downwards_deviation_price=-10,
            index=index,
            device=device,
        ),
        FlowCommitment(
            name="consumption peak",
            quantity=0,
            upwards_deviation_price=80,
            _type="any",
            index=index,
            device=device,
        ),
        FlowCommitment(
            name="production peak",
            quantity=0,
            downwards_deviation_price=-80,
            _type="any",
            index=index,
            device=device,
        ),
    ]
    return dict(
        device_constraints=[make_battery_constraints(power_capacity=1.0)],
        ems_constraints=ems_constraints,
        commitments=commitments,
        initial_stock=0.5,
    )


def scenario_two_devices_with_stock_commitment():
    """Two batteries scheduled together, incl. a StockCommitment on one of them."""
    index = make_index()
    prices = make_prices(index)
    commitments = [
        FlowCommitment(
            name="energy",
            quantity=0,
            upwards_deviation_price=prices,
            downwards_deviation_price=prices,
            index=index,
            device=pd.Series([[0, 1]] * len(index), index=index),
            device_group=pd.Series(["site", "site"], index=[0, 1]),
        ),
        StockCommitment(
            name="prefer a full storage sooner",
            quantity=0.5,
            upwards_deviation_price=0,
            downwards_deviation_price=-0.1,
            index=index,
            device=pd.Series(0, index=index),
        ),
    ]
    return dict(
        device_constraints=[
            make_battery_constraints(),
            make_battery_constraints(power_capacity=0.3, soc_at_start=0.2),
        ],
        ems_constraints=initialize_df(COLUMNS, START, END, RESOLUTION),
        commitments=commitments,
        initial_stock=[0.5, 0.2],
    )


def scenario_infeasible():
    """A battery with an unreachable stock target (given its tiny power capacity)."""
    index = make_index()
    prices = make_prices(index)
    device_constraints = make_battery_constraints(power_capacity=0.01)
    device_constraints.loc[index[2], "equals"] = 0.4
    return dict(
        device_constraints=[device_constraints],
        ems_constraints=initialize_df(COLUMNS, START, END, RESOLUTION),
        commitments=[make_energy_commitment(index, prices)],
        initial_stock=0.5,
    )


def run_with_solver(app, solver: str, make_scenario):
    """Run a freshly built scenario with the given solver configured."""
    original_solver = app.config["FLEXMEASURES_LP_SOLVER"]
    app.config["FLEXMEASURES_LP_SOLVER"] = solver
    try:
        # Rebuild the scenario for each run, because device_scheduler mutates
        # its inputs (e.g. it adds columns to the commitment DataFrames).
        return device_scheduler(**make_scenario())
    finally:
        app.config["FLEXMEASURES_LP_SOLVER"] = original_solver


def scenario_one_way_consumer():
    """A consumption-only device (no downwards power), whose sign binaries are dropped entirely.

    One backend dropping the vacuous sign constraints while the other keeps them would still agree on the schedule,
    so this scenario mainly guards the sparse construction path (empty and partial sign constraint sets).
    """
    index = make_index()
    prices = make_prices(index)
    device_constraints = initialize_df(COLUMNS, START, END, RESOLUTION)
    device_constraints["derivative max"] = 0.5
    device_constraints["derivative min"] = 0
    device_constraints.loc[index[-1], "equals"] = 2  # consume 2 units by the end
    return dict(
        device_constraints=[device_constraints],
        ems_constraints=initialize_df(COLUMNS, START, END, RESOLUTION),
        commitments=[make_energy_commitment(index, prices)],
    )


def scenario_ems_level_flow_commitment():
    """Two devices under an EMS-level flow commitment, which names no device.

    Such a commitment binds the summed flow of all devices,
    via ``ems_flow_commitment_equalities`` rather than the grouped constraints,
    so it is the case that distinguishes the two constraint families.
    """
    index = make_index()
    prices = make_prices(index)
    return dict(
        device_constraints=[make_battery_constraints(), make_battery_constraints()],
        ems_constraints=initialize_df(COLUMNS, START, END, RESOLUTION),
        commitments=[
            FlowCommitment(
                name="EMS target",
                index=index,
                quantity=0.1,
                upwards_deviation_price=prices,
                downwards_deviation_price=prices,
            )
        ],
        initial_stock=[0.5, 0.5],
    )


def scenario_ems_level_commodity_commitment():
    """An EMS-level flow commitment scoped to one commodity's devices.

    Device 0 carries the commodity, device 1 does not,
    so the commitment must bind device 0's flow only --
    exercising the commodity_devices lookup rather than the sum-over-all-devices fallback.
    Device 1's flow is priced by its own commitment, so the optimum is unique
    and both backends must land on the same vertex (an unpriced device leaves a
    degenerate optimum, whose vertex moved when HiGHS 1.16 rewrote its presolve).
    """
    index = make_index()
    prices = make_prices(index)
    commodity_commitment = FlowCommitment(
        name="gas target",
        index=index,
        quantity=0.1,
        upwards_deviation_price=prices,
        downwards_deviation_price=prices,
    )
    frame = commodity_commitment.to_frame()
    frame["commodity"] = "gas"
    # Name the commodity's device without scoping the commitment to a device
    # group, so it still routes through ems_flow_commitment_equalities.
    scoping = FlowCommitment(
        name="gas scope",
        index=index,
        quantity=0,
        upwards_deviation_price=0,
        downwards_deviation_price=0,
        device=pd.Series(0, index=index),
    ).to_frame()
    scoping["commodity"] = "gas"
    return dict(
        device_constraints=[make_battery_constraints(), make_battery_constraints()],
        ems_constraints=initialize_df(COLUMNS, START, END, RESOLUTION),
        commitments=[frame, scoping, make_energy_commitment(index, prices, devices=1)],
        initial_stock=[0.5, 0.5],
    )


def make_flow_device(derivative_min: float, derivative_max: float) -> pd.DataFrame:
    """A device with no stock limits, free to flow within the given band."""
    device_constraints = initialize_df(COLUMNS, START, END, RESOLUTION)
    device_constraints["min"] = -1000
    device_constraints["max"] = 1000
    device_constraints["derivative min"] = derivative_min
    device_constraints["derivative max"] = derivative_max
    return device_constraints


def scenario_chp_coupling_groups():
    """A CHP whose gas input, heat output and power output are hard-coupled.

    Every device's flow is pinned to the group's common normalised flow, scaled by its coefficient,
    so the direct backend has to model coupling_groups or the three devices move independently.
    """
    index = make_index()
    prices = make_prices(index)
    return dict(
        device_constraints=[
            make_flow_device(0, 1),  # gas in
            make_flow_device(-1, 0),  # heat out
            make_flow_device(-1, 0),  # power out
        ],
        ems_constraints=initialize_df(COLUMNS, START, END, RESOLUTION),
        commitments=[
            make_energy_commitment(index, prices, devices=2),
            make_energy_commitment(index, -prices / 4, devices=0),
        ],
        initial_stock=[0.0, 0.0, 0.0],
        coupling_groups={"chp": [(0, 1.0), (1, -0.5), (2, -0.3)]},
    )


def scenario_chp_coupling_groups_next_to_operation_mode():
    """A coupled CHP that needs a normalised flow above 1, next to another device with an operation mode.

    The small coefficients let the gas input reach its full flow only at a normalised flow of 10.
    The operation mode (power band) on the fourth device adds binary band columns to the model,
    which must not spill over onto the coupling group's normalised flow (#2605).
    """
    index = make_index()
    prices = make_prices(index)
    banded_device = make_flow_device(0, 1)
    banded_device["derivative equals"] = 0.3
    return dict(
        device_constraints=[
            make_flow_device(0, 1),  # gas in
            make_flow_device(-1, 0),  # heat out
            make_flow_device(-1, 0),  # power out
            banded_device,
        ],
        ems_constraints=initialize_df(COLUMNS, START, END, RESOLUTION),
        commitments=[
            make_energy_commitment(index, prices, devices=2),
            make_energy_commitment(index, -prices / 4, devices=0),
        ],
        initial_stock=[0.0, 0.0, 0.0, 0.0],
        coupling_groups={"chp": [(0, 0.1), (1, -0.05), (2, -0.03)]},
        device_power_bands=[None, None, None, [(0.2, 0.5)]],
    )


def scenario_operation_modes_with_their_own_efficiency():
    """A battery that converts better at high power, sharing its stock with a heat pump that switches on a less efficient backup.

    The modes cover each kind of power variable per band: one-way in either direction, through zero, and a fixed power.
    A stock commitment with a non-convex cost curve brings in the commitments' big-Ms, which are derived from the efficiencies of the modes.
    """
    index = make_index()
    prices = make_prices(index)
    battery = make_battery_constraints()
    heat_pump = make_battery_constraints()
    heat_pump["derivative min"] = 0
    heat_pump["stock delta"] = -0.6
    return dict(
        device_constraints=[battery, heat_pump],
        ems_constraints=initialize_df(COLUMNS, START, END, RESOLUTION),
        commitments=[
            make_energy_commitment(index, prices, devices=0),
            make_energy_commitment(index, prices * 1.01, devices=1),
            StockCommitment(
                name="stock",
                index=index,
                quantity=0.3,
                upwards_deviation_price=0.5,
                downwards_deviation_price=1.5,
                device=pd.Series(0, index=index),
            ),
        ],
        initial_stock=[0.5, 0.5],
        stock_groups={0: [0, 1]},
        device_power_bands=[
            [
                PowerBand(-0.1, 0.1, up_efficiency=0.7, down_efficiency=0.75),
                PowerBand(0.1, 0.5, up_efficiency=tuple(np.linspace(0.8, 0.9, 24))),
                PowerBand(-0.5, -0.1, down_efficiency=0.92),
            ],
            [
                PowerBand(0, 0),
                PowerBand(0.1, 0.1, up_efficiency=3.5),
                PowerBand(0.4, 0.4, up_efficiency=1.7),
            ],
        ],
    )


def scenario_internal_commodity_balance():
    """A heat node with a producer and a fixed consumer, and no grid connection.

    The node stores nothing, so the two devices' flows must cancel at every time step.
    The consumer's draw is pinned by "derivative equals",
    so the balance is what forces the producer to match it:
    drop the constraint and the producer has no reason to run at all.
    """
    index = make_index()
    prices = make_prices(index)
    consumer = make_flow_device(-1, 0)
    consumer["derivative equals"] = -0.4
    return dict(
        device_constraints=[
            make_flow_device(0, 1),  # heat producer, free within its band
            consumer,  # heat consumer, fixed draw
            make_battery_constraints(),
        ],
        ems_constraints=initialize_df(COLUMNS, START, END, RESOLUTION),
        commitments=[make_energy_commitment(index, prices, devices=2)],
        initial_stock=[0.0, 0.0, 0.5],
        balance_groups={"heat": [0, 1]},
    )


def scenario_tied_commitments():
    """Two commitments that constrain the solver identically, one of them not convex on its own.

    One of them carries the pair on their summed prices, so the pair needs no sign variables and the problem stays a linear program.
    Both backends have to share the merged sub-commitment's cost out by each member's own prices, so that both report the same cost per commitment,
    which is why this belongs in the equivalence set rather than in one backend's own tests.
    """
    index = make_index()
    device_constraints = initialize_df(COLUMNS, START, END, RESOLUTION)
    device_constraints["derivative max"] = 0.5
    device_constraints["derivative min"] = -0.5
    return dict(
        device_constraints=[device_constraints],
        ems_constraints=initialize_df(COLUMNS, START, END, RESOLUTION),
        commitments=[
            FlowCommitment(
                name="rewarded downwards",
                quantity=0,
                upwards_deviation_price=0,
                downwards_deviation_price=50,
                index=index,
            ),
            FlowCommitment(
                name="expensive upwards",
                quantity=0,
                upwards_deviation_price=100,
                downwards_deviation_price=0,
                index=index,
            ),
        ],
    )


#: The capacity of each phase in the scenarios below: a hard one, and a lower one with a breach price.
PHASE_CAPACITY, PHASE_SOFT_CAPACITY = 0.3, 0.25
#: A single-phase load on the first phase, next to a three-phase battery and a single-phase charger there.
PHASE_LOAD = 0.1


def _phase_breach(index, phase: int, devices: list[int], shares: dict | None):
    return FlowCommitment(
        name=f"phase {phase} breaches",
        quantity=PHASE_SOFT_CAPACITY,
        upwards_deviation_price=60,
        downwards_deviation_price=0,
        index=index,
        device=pd.Series([devices] * len(index), index=index),
        device_group=pd.Series({d: f"phase {phase}" for d in devices}),
        device_share=shares,
    )


def _phase_scenario(batteries: list[pd.DataFrame], shares_per_phase, **kwargs):
    """The given battery (or batteries, one per phase), a charger and a load on the first phase, and one capacity per phase."""
    index = make_index()
    n = len(batteries)
    charger = make_battery_constraints(
        soc_at_start=0, soc_max=1, power_capacity=0.2, roundtrip_efficiency=1
    )
    charger["derivative min"] = 0
    charger.loc[index[-1], "min"] = 1
    load = initialize_df(COLUMNS, START, END, RESOLUTION)
    load["derivative equals"] = PHASE_LOAD
    capacity = initialize_df(COLUMNS, START, END, RESOLUTION)
    capacity["derivative max"] = PHASE_CAPACITY
    capacity["derivative min"] = -PHASE_CAPACITY
    groups = [[phase % n] + ([n, n + 1] if phase == 0 else []) for phase in range(3)]
    return dict(
        device_constraints=[*batteries, charger, load],
        ems_constraints=[capacity.copy() for _ in groups],
        ems_constraint_groups=groups,
        ems_constraint_shares=shares_per_phase,
        commitments=[
            FlowCommitment(
                name="energy",
                quantity=0,
                upwards_deviation_price=make_prices(index),
                downwards_deviation_price=make_prices(index),
                index=index,
                device=pd.Series([list(range(n + 2))] * len(index), index=index),
                device_group=pd.Series({d: "site" for d in range(n + 2)}),
            ),
            *(
                _phase_breach(
                    index, phase, groups[phase], (shares_per_phase or [None] * 3)[phase]
                )
                for phase in range(3)
            ),
        ],
        initial_stock=0,
        **kwargs,
    )


def scenario_shares_on_three_phases():
    """A battery with a third of its power on each phase, where the phases have a hard and a breach-priced capacity."""
    battery = make_battery_constraints(
        soc_at_start=0, soc_max=6, power_capacity=1.2, roundtrip_efficiency=0.9
    )
    return _phase_scenario([battery], [{0: 1 / 3}] * 3)


def scenario_coupled_batteries_on_three_phases():
    """The same battery, described as one third of a battery per phase, coupled to run in step."""
    thirds = [
        make_battery_constraints(
            soc_at_start=0, soc_max=2, power_capacity=0.4, roundtrip_efficiency=0.9
        )
        for _ in range(3)
    ]
    return _phase_scenario(
        thirds, None, coupling_groups={"battery": [(0, 1.0), (1, 1.0), (2, 1.0)]}
    )


@pytest.mark.parametrize("solver", ["appsi_highs", "highspy"])
def test_shares_match_coupled_devices(app, solver):
    """One device with a share on each phase is the model of coupled devices, one per phase, also for a battery that runs both ways."""
    schedule, costs, results, _ = run_with_solver(
        app, solver, scenario_shares_on_three_phases
    )
    coupled, coupled_costs, coupled_results, _ = run_with_solver(
        app, solver, scenario_coupled_batteries_on_three_phases
    )
    assert results.solver.termination_condition == "optimal"
    assert coupled_results.solver.termination_condition == "optimal"
    assert costs == pytest.approx(coupled_costs, abs=1e-5)
    battery, charger, load = schedule
    np.testing.assert_allclose(battery, sum(coupled[:3]), atol=1e-5)
    np.testing.assert_allclose(charger, coupled[3], atol=1e-5)
    # The first phase, which the other devices are on, is what limits the battery, in both directions.
    first_phase = battery / 3 + charger + load
    assert first_phase.max() == pytest.approx(PHASE_CAPACITY, abs=1e-6)
    assert first_phase.min() >= -PHASE_CAPACITY - 1e-6
    assert (battery / 3).min() == pytest.approx(-PHASE_CAPACITY, abs=1e-6)


@pytest.mark.parametrize(
    "make_scenario",
    [
        scenario_battery_with_prices,
        scenario_shares_on_three_phases,
        scenario_battery_with_soc_targets,
        scenario_stock_delta_outrunning_the_battery,
        scenario_battery_with_site_capacity_and_breach_prices,
        scenario_two_devices_with_stock_commitment,
        scenario_one_way_consumer,
        scenario_ems_level_flow_commitment,
        scenario_ems_level_commodity_commitment,
        scenario_chp_coupling_groups,
        scenario_chp_coupling_groups_next_to_operation_mode,
        scenario_operation_modes_with_their_own_efficiency,
        scenario_internal_commodity_balance,
        scenario_tied_commitments,
    ],
    ids=lambda f: f.__name__.replace("scenario_", ""),
)
def test_highspy_matches_pyomo(app, make_scenario):
    """The direct highspy backend should produce the same schedules and costs as the Pyomo backend."""
    schedule_p, costs_p, results_p, model_p = run_with_solver(
        app, "appsi_highs", make_scenario
    )
    schedule_h, costs_h, results_h, model_h = run_with_solver(
        app, "highspy", make_scenario
    )

    assert results_p.solver.termination_condition == "optimal"
    assert results_h.solver.termination_condition == "optimal"
    assert results_h.solver.status == "ok"

    # Same schedule for every device
    assert len(schedule_p) == len(schedule_h)
    for d in range(len(schedule_p)):
        assert schedule_p[d].index.equals(schedule_h[d].index)
        np.testing.assert_allclose(
            schedule_p[d].values, schedule_h[d].values, atol=1e-5
        )

    # Same total costs and same per-commitment costs
    assert costs_h == pytest.approx(costs_p, abs=1e-5)
    assert set(model_p.commitment_costs.keys()) == set(model_h.commitment_costs.keys())
    for c in model_p.commitment_costs:
        assert model_h.commitment_costs[c] == pytest.approx(
            model_p.commitment_costs[c], abs=1e-5
        )


def test_highspy_matches_pyomo_on_the_stock_delta_slack(app):
    """Both backends leave the same part of an outrunning stock delta unapplied, and only as much as needed."""
    _, _, results_p, model_p = run_with_solver(
        app, "appsi_highs", scenario_stock_delta_outrunning_the_battery
    )
    _, _, results_h, model_h = run_with_solver(
        app, "highspy", scenario_stock_delta_outrunning_the_battery
    )
    assert results_p.solver.termination_condition == "optimal"
    assert results_h.solver.termination_condition == "optimal"

    assert list(model_p.sd) == list(model_h.sd) == [0]
    slack_p = np.array([model_p.stock_delta_slack[0, j].value for j in model_p.j])
    slack_h = np.array([model_h.stock_delta_slack[0, j].value for j in model_h.j])
    np.testing.assert_allclose(slack_p, slack_h, atol=1e-5)

    # Usage left unserved in the usage hours, gain left unabsorbed in the gain hours,
    # and never more than the stock delta itself.
    delta = scenario_stock_delta_outrunning_the_battery()["device_constraints"][0][
        "stock delta"
    ].to_numpy()
    assert (slack_p * delta <= 1e-9).all()
    assert (np.abs(slack_p) <= np.abs(delta) + 1e-9).all()
    assert slack_p.max() > 0 and slack_p.min() < 0


def test_highspy_matches_pyomo_when_infeasible(app):
    """Both backends should report an infeasible problem the same way."""
    schedule_p, costs_p, results_p, _ = run_with_solver(
        app, "appsi_highs", scenario_infeasible
    )
    schedule_h, costs_h, results_h, _ = run_with_solver(
        app, "highspy", scenario_infeasible
    )

    # This is the check the StorageScheduler performs to raise an InfeasibleProblemException,
    # which fails the scheduling job.
    assert "infeasible" in results_p.solver.termination_condition
    assert "infeasible" in results_h.solver.termination_condition

    # Mirrored fallback behavior: no costs (all variables at zero)
    assert costs_p == costs_h == 0


def test_unsupported_argument_is_rejected_not_ignored():
    """A device_scheduler argument the direct backend cannot model must raise.

    ``device_scheduler`` forwards its arguments to the direct HiGHS backend by name.
    Whoever adds the next scheduling parameter (``coupling_groups`` in #2218, ``balance_groups`` in #2289)
    works on the Pyomo model,
    and a parameter that never reached the backend would not fail --
    it would produce a schedule computed as if the constraint had never been requested.
    Since ``highspy`` is the default solver, that would be silently wrong.
    """
    real_device_scheduler = linear_optimization.device_scheduler

    def device_scheduler_of_the_future(
        device_constraints,
        ems_constraints,
        future_parameter=None,
    ):
        """Stand-in for a device_scheduler that grew a parameter."""

    linear_optimization.device_scheduler = device_scheduler_of_the_future
    try:
        arguments = dict(
            device_constraints=[], ems_constraints=None, future_parameter=None
        )

        # Left at its default, the new parameter costs existing callers nothing.
        forwarded = linear_optimization._arguments_for_highspy_backend(arguments)
        assert "future_parameter" not in forwarded
        assert set(forwarded) == {"device_constraints", "ems_constraints"}

        # Actually set, it must be reported rather than dropped.
        arguments["future_parameter"] = {"some group": [(0, 1.0)]}
        with pytest.raises(NotImplementedError, match="future_parameter"):
            linear_optimization._arguments_for_highspy_backend(arguments)
    finally:
        linear_optimization.device_scheduler = real_device_scheduler


def test_every_device_scheduler_argument_currently_reaches_the_backend():
    """The direct backend supports the whole current device_scheduler signature."""
    declared = set(inspect.signature(device_scheduler).parameters)
    supported = set(inspect.signature(device_scheduler_highspy).parameters)
    assert declared <= supported, declared - supported
