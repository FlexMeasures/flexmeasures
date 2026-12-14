"""The response curve builder takes a device's setpoint to be linear between the breakpoints it enumerates: tests that guard that assumption.

The builder checks each segment, and splits one where the setpoint it serves leaves the line (see :meth:`StorageScheduler._response_curve`).
These tests drop breakpoints on purpose, to see the check recover them.
"""

from __future__ import annotations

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
