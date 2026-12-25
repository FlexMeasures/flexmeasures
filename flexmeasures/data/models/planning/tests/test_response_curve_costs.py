"""Tripwires for the costs a response curve weighs: each must be convex and piecewise linear, with breakpoints the builder enumerates.

A curve's segments are straight only as long as that holds (see ``StorageScheduler.CHECK_CURVE_SEGMENTS``).
So a new cost must either take one of the forms the builder knows (and checks, see ``StorageScheduler._check_curve_costs``),
or come with its breakpoints, and be declared here.
"""

from __future__ import annotations

import ast
import inspect
import pathlib

import pytest

from flexmeasures.data.models.planning.curve_chain import ConvexPWL
from flexmeasures.data.models.planning.storage import StorageScheduler

#: Per parameter of ``StorageScheduler._response_curve`` that carries a cost: its form, and how its breakpoints reach ``_kink_deviations``.
COST_PARAMETERS = {
    "kinks": "kinks at the connection, (position, slope[, side]): each position is a breakpoint",
    "device_kinks": "kinks in the device's own power, (position, slope[, side]): each position is a breakpoint",
    "energy_value": "the device's values of energy, a tilt at its plan: the plan is a breakpoint",
    "downstream": "later devices, whose least costs are ConvexPWL (see _downstream_costs): their xs are breakpoints",
    "own_costs": "per range, what a device whose modes convert at their own efficiencies pays or saves itself, a ConvexPWL (see _device_setpoint_costs): its xs are breakpoints",
}

#: The parameters of ``StorageScheduler._response_curve`` that carry no cost.
OTHER_PARAMETERS = {"ranges", "p", "planned_connection_power", "tolerance"}

#: Per commitment the planning package builds (by name, with ``{}`` for what varies), how a response curve counts it.
#: A new commitment trips :func:`test_every_commitment_is_declared_for_the_curves` until it is declared here,
#: either as a cost the curve weighs (in one of the forms of ``COST_PARAMETERS``), or as one it does not weigh, and why.
COMMITMENTS = {
    "{} net energy": "the price kink at the connection (see _kink_slopes)",
    "{} all consumption breaches": "a breach-priced site capacity, a kink at the connection (see _kink_slopes)",
    "{} all production breaches": "a breach-priced site capacity, a kink at the connection (see _kink_slopes)",
    "{} any consumption breach": "the window's peak breach, a kink at the connection (see _peak_breach_kinks)",
    "{} any production breach": "the window's peak breach, a kink at the connection (see _peak_breach_kinks)",
    "group {} all consumption breaches": "a breach-priced group capacity, a kink in the device's power (see _group_kinks)",
    "group {} all production breaches": "a breach-priced group capacity, a kink in the device's power (see _group_kinks)",
    "any soc minima": "in the device's values of energy, as hard stock limits (see _device_energy_values)",
    "all soc minima": "in the device's values of energy, as hard stock limits (see _device_energy_values)",
    "any soc maxima": "in the device's values of energy, as hard stock limits (see _device_energy_values)",
    "all soc maxima": "in the device's values of energy, as hard stock limits (see _device_energy_values)",
    "any soc targets": "in the device's values of energy, as hard stock limits (see _device_energy_values)",
    "all soc targets": "in the device's values of energy, as hard stock limits (see _device_energy_values)",
    "(custom)": "a custom commitment per slot: a kink at the connection or in the device's power (see _custom_connection_kinks and _group_kinks); one on the window's peak is not weighed",
    "prefer a full storage {} sooner": "not weighed: a tie-break of the plan, too small to price a deviation",
    "{} consumption peak": "not weighed: the site's peak price is not a kink of the curve yet",
    "{} production peak": "not weighed: the site's peak price is not a kink of the curve yet",
    "group {} any consumption breach": "not weighed: a group's peak breach is not a kink of the curve yet",
    "group {} any production breach": "not weighed: a group's peak breach is not a kink of the curve yet",
    "any consumption breach device {}": "not weighed: a device's peak breach is not a kink of the curve yet",
    "all consumption breaches device {}": "a breach-priced device capacity, a kink in the device's power, also for a device alone on its connection (see _group_kinks)",
    "any production breach device {}": "not weighed: a device's peak breach is not a kink of the curve yet",
    "all production breaches device {}": "a breach-priced device capacity, a kink in the device's power, also for a device alone on its connection (see _group_kinks)",
}


def _commitment_names() -> set[str]:
    """The names of the commitments built anywhere in the planning package, from its source: ``{}`` for a formatted part, ``(custom)`` for a name taken from the user's spec."""
    names = set()
    package = pathlib.Path(inspect.getfile(StorageScheduler)).parent
    for path in package.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Call):
                continue
            function = node.func
            called = (
                function.id
                if isinstance(function, ast.Name)
                else getattr(function, "attr", "")
            )
            if not called.endswith("Commitment"):
                continue
            name = {k.arg: k.value for k in node.keywords}.get("name")
            if isinstance(name, ast.Constant):
                names.add(name.value)
            elif isinstance(name, ast.JoinedStr):
                names.add(
                    "".join(
                        part.value if isinstance(part, ast.Constant) else "{}"
                        for part in name.values
                    )
                )
            else:
                names.add("(custom)")
    return names


def test_every_commitment_is_declared_for_the_curves():
    """Every commitment the planning package builds is declared in ``COMMITMENTS``, with how a response curve counts it, and no declared one is gone."""
    names = _commitment_names()
    assert (
        names - set(COMMITMENTS) == set()
    ), "New commitments: declare how a response curve counts each, as a cost it weighs in a convex piecewise-linear form whose breakpoints it enumerates, or as one it does not weigh."
    assert set(COMMITMENTS) - names == set(), "Declared commitments that are gone."


def test_every_cost_the_curve_takes_is_declared():
    """Every parameter of ``StorageScheduler._response_curve`` is declared, as a cost (with its form and breakpoints) or as none."""
    parameters = set(inspect.signature(StorageScheduler._response_curve).parameters)
    assert (
        parameters == set(COST_PARAMETERS) | OTHER_PARAMETERS
    ), "Declare each new parameter of the curve builder: if it carries a cost, its convex piecewise-linear form and how its breakpoints reach `_kink_deviations`."


DEVICE = dict(ranges=[(-1.0, 1.0)], p=0.0, value_up=0.5, value_down=0.5)


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(kinks=[(0.0, 1.0, 1, 0.5)]),
        dict(kinks=[(0.0, lambda z: z**2)]),
        dict(kinks=[(0.0, 1.0, 2)]),
        dict(kinks=[lambda z: z**2]),
        dict(device_kinks=[(0.0, 1.0, 1, 0.5)]),
        dict(energy_value=(0.0, 1.0, 0.5, 0.5, 0.1)),
        dict(energy_value=(0.0, 1.0, 0.5, 0.5), downstream=[{**DEVICE, "cost": 1.0}]),
        dict(
            energy_value=(0.0, 1.0, 0.5, 0.5),
            downstream=[{**DEVICE, "value_up": lambda u: u**2}],
        ),
        dict(energy_value=(0.0, 1.0, 0.5, 0.5), own_costs=[lambda u: u**2]),
        dict(
            energy_value=(0.0, 1.0, 0.5, 0.5),
            own_costs=[ConvexPWL((-1.0, 0.5), (0.0, 0.1))],
        ),
        dict(energy_value=(0.0, 1.0, 0.5, 0.5), own_costs=[]),
    ],
    ids=[
        "a kink with a fourth term",
        "a kink with a callable slope",
        "a kink with an unknown side",
        "a callable cost",
        "a group kink with a fourth term",
        "a value of energy with a fifth term",
        "a later device with an unknown cost",
        "a later device with a callable value",
        "a callable cost of its own",
        "a cost of its own on another range",
        "a range without a cost of its own",
    ],
)
def test_a_cost_the_curve_does_not_know_raises(kwargs):
    """A cost in a form the builder does not know to be convex and piecewise linear raises, rather than give a curve whose segments may not be straight."""
    assert StorageScheduler.CHECK_CURVE_SEGMENTS, "the tests check every curve"
    arguments = dict(kinks=[(0.0, 1.0)])
    arguments.update(kwargs)
    kinks = arguments.pop("kinks")
    with pytest.raises(TypeError, match="piecewise|kinks|four numbers|numbers|pairs"):
        StorageScheduler._response_curve(
            [(-1.0, 1.0)], 0.0, 0.0, kinks, 1e-6, **arguments
        )


def test_the_costs_the_curve_knows_pass():
    """Kinks with and without a side, values of energy and a later device in the chain, as the scheduler passes them, build a curve."""
    curve = StorageScheduler._response_curve(
        [(-1.0, 1.0)],
        0.0,
        0.0,
        [(0.0, 1.0), (0.5, 2.0, 1), (-0.5, 2.0, -1), (0.2, 1.0, 0)],
        1e-6,
        device_kinks=[(0.3, 0.5)],
        energy_value=(0.0, 1.0, 0.5, 0.5),
        downstream=[{**DEVICE, "device_kinks": [(0.1, 0.2)]}],
    )
    assert len(curve[0]) >= 1


def test_a_cost_of_its_own_passes():
    """A cost of its own per range, for the device and for a later one in the chain, as the scheduler passes them, builds a curve."""
    own_costs = [ConvexPWL((-1.0, 0.0, 1.0), (0.2, 0.0, 0.1))]
    curve = StorageScheduler._response_curve(
        [(-1.0, 1.0)],
        0.0,
        0.0,
        [(0.0, 1.0)],
        1e-6,
        energy_value=(0.0, 1.0, 0.0, 0.0),
        own_costs=own_costs,
        downstream=[{**DEVICE, "own_costs": own_costs}],
    )
    assert len(curve[0]) >= 1
