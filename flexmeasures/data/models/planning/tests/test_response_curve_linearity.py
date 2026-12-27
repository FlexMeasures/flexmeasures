"""The response curve builder takes a device's setpoint to be linear between the breakpoints it enumerates: tests that guard that assumption.

With ``StorageScheduler.CHECK_CURVE_SEGMENTS`` on (as for every test here, see conftest.py), the builder checks each segment and raises where one does not give the best setpoint.
These tests drop breakpoints on purpose, to see that check raise, and see it accept setpoints that cost the same.
"""

from __future__ import annotations

import pytest

from flexmeasures.data.models.planning.exceptions import ResponseCurveSegmentError
from flexmeasures.data.models.planning.storage import StorageScheduler

HARD = StorageScheduler.HARD_KINK_PRICE
TOLERANCE = 1e-6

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


def _curve(site: dict):
    kwargs = {
        key: value
        for key, value in site.items()
        if key not in ("ranges", "p", "planned", "kinks")
    }
    return StorageScheduler._response_curve(
        site["ranges"], site["p"], site["planned"], site["kinks"], TOLERANCE, **kwargs
    )


@pytest.mark.parametrize("drop", ["all", "every other"])
@pytest.mark.parametrize("site", SITES.values(), ids=SITES.keys())
def test_a_breakpoint_the_builder_misses_makes_the_check_raise(monkeypatch, site, drop):
    """Dropping breakpoints from the ones the builder enumerates (all but the outermost, or every other one) leaves a segment that is not straight, and the check says so.

    With every breakpoint, the same site builds its curve without an error.
    """
    assert StorageScheduler.CHECK_CURVE_SEGMENTS, "the tests check every curve"
    assert len(_curve(site)[0]) > 2, "the curve has breakpoints to miss"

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
    with pytest.raises(ResponseCurveSegmentError, match="a breakpoint is missing"):
        _curve(site)


def test_a_tie_between_ranges_is_no_missing_breakpoint():
    """A PV panel before a charger, while an export pays nothing: curtailing 1.4 kW costs as much as letting the charger take it.

    Which of the two is nearest the plan changes along the curve, but both are right, so the check lets the curve keep to one.
    """
    curve = StorageScheduler._response_curve(
        [(-6.0, 0.0)],
        -0.8,
        0.0,
        [(0.0, 190.0), (12.0, HARD, 1), (-12.0, HARD, -1)],
        TOLERANCE,
        device_kinks=[],
        energy_value=(-27.0, 163.0, 0.0, 0.0),
        downstream=[
            dict(
                ranges=[(-4.8, -1.4), (0.0, 0.0)],
                p=-4.8,
                value_up=0.0,
                value_down=0.0,
                device_kinks=[(0.45, HARD)],
            ),
        ],
    )
    assert len(curve[0]) > 1
